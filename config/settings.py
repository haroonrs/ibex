from functools import lru_cache
from typing import Literal, Optional

from pydantic_settings import BaseSettings, SettingsConfigDict

ModelTier = Literal["low", "high"]


class Settings(BaseSettings):
    """Single source of truth for every environment-configurable knob in the
    project, including every max-attempts/retry cap that bounds a loop."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=True)

    # --- LLM providers -----------------------------------------------------
    GROQ_API_KEY: Optional[str] = None
    GROQ_MODEL_ID: str = "llama-3.3-70b-versatile"

    OPENAI_API_KEY: Optional[str] = None
    OPENAI_MODEL_ID: str = "gpt-4o"

    OLLAMA_MODEL_ID: str = "qwen2.5:7b"
    OLLAMA_HOST: Optional[str] = None

    # --- LLM router ----------------------------------------------------------
    # "low" = open-weight model served over a cloud API (Groq). "high" = paid
    # frontier model (OpenAI). Local Ollama is always the last-resort offline
    # fallback for either tier, regardless of these settings.
    BUSINESS_RESEARCH_TIER: ModelTier = "high"
    LEAD_SOURCE_TIER: ModelTier = "high"
    LEAD_PULLER_TIER: ModelTier = "high"
    # OpenAI model for the Lead Puller (contact enrichment), the step that
    # burns most tokens. gpt-4o-mini is far cheaper and has a much higher
    # tokens-per-minute cap, which parallel enrichment batches need. Empty =
    # use OPENAI_MODEL_ID like the other agents.
    LEAD_PULLER_OPENAI_MODEL_ID: Optional[str] = "gpt-4o-mini"

    # Retries on the primary model itself (rate-limit/transient errors) before
    # falling back to the next model in the chain.
    LLM_MAX_RETRIES: int = 2
    LLM_RETRY_DELAY_SECONDS: int = 10

    # --- Search / places APIs ------------------------------------------------
    SERP_API_KEY: Optional[str] = None
    # SerpAPI answers uncached searches in 10-20 s, so a shorter timeout drops results.
    SERPAPI_TIMEOUT_SECONDS: int = 30
    GOOGLE_PLACES_API_KEY: Optional[str] = None

    # --- Web scraping fallback chain ------------------------------------------
    # Hard cap on how many engines the fallback chain will try for a single
    # URL (requests -> scrapling -> crawl4ai -> playwright). Prevents a
    # pathological URL from looping through engines indefinitely.
    SCRAPER_MAX_ATTEMPTS: int = 4
    SCRAPER_REQUEST_TIMEOUT_SECONDS: int = 10
    PLAYWRIGHT_TIMEOUT_MS: int = 15000

    # --- Orchestration ---------------------------------------------------------
    # Max retries Agno's Workflow/Step machinery will attempt for a single
    # step before giving up on that stage.
    WORKFLOW_STEP_MAX_RETRIES: int = 3

    # --- V2 run speed ----------------------------------------------------------
    # Discovery queries and Google Places detail lookups run this many at a time.
    DISCOVERY_CONCURRENCY: int = 6
    PLACES_DETAILS_CONCURRENCY: int = 8
    # Businesses whose websites are scraped at once within one enrichment batch.
    ENRICHMENT_FETCH_CONCURRENCY: int = 6
    # Finished sourcing jobs (and their results) are kept in memory this long.
    SOURCING_JOB_TTL_SECONDS: int = 3600
    # Background sourcing runs allowed at once (each one spends API credit).
    MAX_RUNNING_SOURCING_JOBS: int = 2

    # --- Run cost estimates (USD list prices; override as JSON / numbers) -------
    # Per million tokens. A model missing here is reported with tokens only.
    LLM_PRICES_PER_MILLION: dict[str, dict[str, float]] = {
        "gpt-4o": {"input": 2.50, "cached_input": 1.25, "output": 10.00},
        "gpt-4o-mini": {"input": 0.15, "cached_input": 0.075, "output": 0.60},
        "gpt-4.1": {"input": 2.00, "cached_input": 0.50, "output": 8.00},
        "gpt-4.1-mini": {"input": 0.40, "cached_input": 0.10, "output": 1.60},
        "llama-3.3-70b-versatile": {"input": 0.59, "output": 0.79},
    }
    SERPAPI_COST_PER_SEARCH: float = 0.015
    GOOGLE_PLACES_TEXT_SEARCH_COST: float = 0.032
    GOOGLE_PLACES_DETAILS_COST: float = 0.020

    # --- Frontend --------------------------------------------------------------
    BACKEND_URL: str = "http://localhost:8000"

    # --- Lead Hub hand-off -------------------------------------------------------
    # Base URL of the Lead Hub REST API (leadhubexport). Each run's leads are
    # POSTed to its /webScrapingLeads endpoint; this service no longer writes
    # to the database itself. Empty = results are only returned to the caller.
    LEAD_HUB_API_URL: Optional[str] = None
    LEAD_HUB_TIMEOUT_SECONDS: int = 60

    # --- Central AWS PostgreSQL database --------------------------------------
    # Used only by the scripts/ database utilities, not by the API.
    # Example only: postgresql://user:password@host:5432/database?sslmode=require
    # Keep the real value in .env or an AWS secret, never in source control.
    AWS_POSTGRES_DSN: Optional[str] = None
    AWS_OUTPUT_CONFIG_FILE: Optional[str] = None

    # --- Debugging ---------------------------------------------------------------
    DEBUG_MODE: bool = False
    # Emit each discovered source and lead as one structured JSON log line.
    # Useful for the backend-only AWS proof of concept; disable after the
    # PostgreSQL handoff is enabled if contact data should not remain in logs.
    LOG_SOURCING_DETAILS: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()
