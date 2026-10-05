"""Environment-backed application settings."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    rds_host: str
    rds_port: int = 5432
    rds_database: str
    rds_user: str
    rds_password: str
    rds_sslmode: str = "require"
    leads_timestamp_column: str = "created_at"
    zoho_list_key: str | None = None
    zoho_source: str = "zohoexport"
    # Guards for request size: every 10 exported emails cost one Campaigns call.
    export_max_records: int = Field(default=200, ge=1)
    records_max_days: int = Field(default=366, ge=1)
    records_max_rows: int = Field(default=10000, ge=1)

    @property
    def postgres_dsn(self) -> str:
        return (
            f"host={self.rds_host} port={self.rds_port} dbname={self.rds_database} "
            f"user={self.rds_user} password={self.rds_password} sslmode={self.rds_sslmode}"
        )


class ApiSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    cors_origins: str = "http://localhost:3000,http://localhost:5173"