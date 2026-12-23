"""Load OAuth settings from .env and persist the rotated refresh token back to it."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from dotenv import dotenv_values, find_dotenv, load_dotenv, set_key

from .auth import BitrixOAuth, TokenSet
from .client import BitrixClient

log = logging.getLogger(__name__)

# Variables set in the real environment, captured before load_dotenv copies .env into os.environ.
_REAL_ENV_KEYS = frozenset(os.environ)


def env_path() -> Path:
    return Path(os.environ.get("BITRIX_ENV_FILE") or find_dotenv(usecwd=True) or ".env")


def token_secret_id() -> str | None:
    """Secrets Manager secret holding BITRIX_REFRESH_TOKEN (JSON key); if set, used instead of .env."""
    return os.environ.get("BITRIX_TOKEN_SECRET_ID") or None


def _secrets_client():
    import boto3  # only needed when the token lives in Secrets Manager

    return boto3.client("secretsmanager")


def read_secret_refresh_token(secret_id: str) -> str:
    value = _secrets_client().get_secret_value(SecretId=secret_id)["SecretString"]
    return json.loads(value).get("BITRIX_REFRESH_TOKEN", "")


def persist_refresh_token(tokens: TokenSet) -> None:
    """Save the new refresh token; Bitrix invalidates the previous one.

    Goes to the Secrets Manager secret if BITRIX_TOKEN_SECRET_ID is set (other keys in it are
    kept), otherwise to .env.
    """
    os.environ["BITRIX_REFRESH_TOKEN"] = tokens.refresh_token
    secret_id = token_secret_id()
    if not secret_id:
        set_key(env_path(), "BITRIX_REFRESH_TOKEN", tokens.refresh_token, quote_mode="never")
        return
    try:
        client = _secrets_client()
        values = json.loads(client.get_secret_value(SecretId=secret_id)["SecretString"])
        values["BITRIX_REFRESH_TOKEN"] = tokens.refresh_token
        client.put_secret_value(SecretId=secret_id, SecretString=json.dumps(values))
    except Exception:
        # The new token still works in this process; only the next restart would fail.
        log.exception("Could not save the rotated Bitrix refresh token to %s", secret_id)


def load_env() -> None:
    load_dotenv(env_path(), override=False)


def oauth_from_env() -> BitrixOAuth:
    load_env()
    secret_id = token_secret_id()
    # Read the secret directly: an injected env value is stale once the token has rotated.
    refresh_token = read_secret_refresh_token(secret_id) if secret_id else os.environ.get("BITRIX_REFRESH_TOKEN", "")
    return BitrixOAuth(
        client_id=os.environ.get("BITRIX_CLIENT_ID", ""),
        client_secret=os.environ.get("BITRIX_CLIENT_SECRET", ""),
        refresh_token=refresh_token,
        client_endpoint=os.environ.get("BITRIX_CLIENT_ENDPOINT") or None,
        # Empty → https://oauth.bitrix.info/oauth/token/
        oauth_url=os.environ.get("BITRIX_OAUTH_URL") or None,
        on_refresh=persist_refresh_token,
    )


def client_from_env() -> BitrixClient:
    return BitrixClient(oauth_from_env())


@dataclass
class ExportDefaults:
    form_name: str | None = None
    date_from: date | None = None
    date_to: date | None = None


def export_defaults() -> ExportDefaults:
    """Default filters from BITRIX_FORM_NAME / BITRIX_DATE_FROM / BITRIX_DATE_TO.

    Re-reads the .env file on each call so edits apply to a running API without a restart;
    real environment variables take precedence over the file.
    """
    path = env_path()
    file_values = dotenv_values(path) if path.exists() else {}

    def get(key: str) -> str | None:
        value = os.environ.get(key) if key in _REAL_ENV_KEYS else file_values.get(key)
        return (value or "").strip() or None

    def get_date(key: str) -> date | None:
        value = get(key)
        if value is None:
            return None
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise ValueError(f"{key} must be YYYY-MM-DD, got {value!r}") from None

    return ExportDefaults(
        form_name=get("BITRIX_FORM_NAME"),
        date_from=get_date("BITRIX_DATE_FROM"),
        date_to=get_date("BITRIX_DATE_TO"),
    )
