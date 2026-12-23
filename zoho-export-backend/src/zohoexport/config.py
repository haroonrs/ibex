"""Environment-backed application settings."""

from __future__ import annotations

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    zoho_list_key: str | None = None
    zoho_source: str = "zohoexport"
    export_max_records: int = Field(default=200, ge=1)
    # IANA zone for date-only Leads filters, e.g. 2026-10-01 spans that local day.
    crm_timezone: str = "UTC"

    @field_validator("crm_timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError(f"Unknown CRM_TIMEZONE {value!r}") from exc
        return value


class ApiSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    cors_origins: str = "http://localhost:3000,http://localhost:5173"