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
    # fallback for either tier, regardless of these settings. (The LEAD_PULLER_
    # names are kept for deployed env compatibility; they now drive the V2
    # lead extractor.)
    LEAD_PULLER_TIER: ModelTier = "high"
    # OpenAI model for V2 lead extraction (contact enrichment), the step that
    # burns most tokens. gpt-4o-mini is far cheaper and has a much higher
    # tokens-per-minute cap, which parallel enrichment batches need. Empty =
    # use OPENAI_MODEL_ID like the other agents.
    LEAD_PULLER_OPENAI_MODEL_ID: Optional[str] = "gpt-4o-mini"

    # Retries on the primary model itself (rate-limit/transient errors) before
    # falling back to the next model in the chain.
    LLM_MAX_RETRIES: int = 2
    LLM_RETRY_DELAY_SECONDS: int = 10

    # --- Web search (tools/search_chain.py) ----------------------------------
    # Tried in this order until one returns results. searxng and ddgs are
    # free; tavily and brave are used only when their (free-tier) key is set.
    SEARCH_PROVIDERS: list[str] = ["searxng", "ddgs", "tavily", "brave"]
    # Self-hosted SearXNG with the JSON format enabled (deploy/searxng).
    SEARXNG_URL: Optional[str] = None
    # Engines DDGS may use: "auto" picks among Bing, DuckDuckGo, Yahoo, etc.
    DDGS_BACKEND: str = "auto"
    TAVILY_API_KEY: Optional[str] = None
    BRAVE_SEARCH_API_KEY: Optional[str] = None
    SEARCH_TIMEOUT_SECONDS: int = 15
    # A provider that failed or rate-limited is skipped this long.
    SEARCH_PROVIDER_COOLDOWN_SECONDS: int = 120
    SEARCH_CACHE_TTL_SECONDS: int = 3600

    # --- Google Places discovery (tools/google_places.py) ----------------------
    # Paid, and used only when a run asks for the "google_places" provider.
    # Needs billing enabled and "Places API (New)" turned on for the key.
    GOOGLE_PLACES_API_KEY: Optional[str] = None
    # Hard stop: Places requests allowed in ONE run (each is billed).
    GOOGLE_PLACES_MAX_REQUESTS_PER_RUN: int = 100
    # List price of a Text Search that returns phone and website (Enterprise tier),
    # USD per request; the first 1,000 requests a month are free. An estimate only.
    GOOGLE_PLACES_COST_PER_REQUEST: float = 0.035
    # One search returns at most 60 places, so a city is split into map cells of
    # about this many km a side, never more than the cap per location.
    GOOGLE_PLACES_CELL_KM: float = 6.0
    GOOGLE_PLACES_MAX_CELLS_PER_LOCATION: int = 25

    # --- OpenStreetMap discovery (tools/openstreetmap.py) ----------------------
    NOMINATIM_URL: str = "https://nominatim.openstreetmap.org"
    # Public Overpass servers are often busy; each is tried in turn.
    OVERPASS_URLS: list[str] = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.private.coffee/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
    ]
    # Both public services require an identifying User-Agent.
    OSM_USER_AGENT: str = "AGFinTax-LeadFinder/1.0 (+https://agfintax.com)"

    # --- Overture Maps discovery (tools/overture_places.py) --------------------
    # Free open dataset read straight from the public S3 bucket with DuckDB.
    # Empty release = the newest one. A path (glob of parquet files) overrides
    # the bucket, for a local copy or tests.
    OVERTURE_RELEASE: str = ""
    OVERTURE_PLACES_PATH: str = ""
    # Records the dataset itself rates below this are dropped.
    OVERTURE_MIN_CONFIDENCE: float = 0.7
    # An area wider than this many degrees (a state) isn't searched.
    OVERTURE_MAX_SPAN_DEGREES: float = 1.0

    # --- Foursquare OS Places discovery (tools/foursquare_places.py) -----------
    # Free open data read through Foursquare's Iceberg catalog; needs a free access
    # token from the Foursquare Places Portal. No token = the source is skipped.
    FOURSQUARE_PLACES_TOKEN: Optional[str] = None
    FOURSQUARE_CATALOG_URL: str = "https://catalog.h3-hub.foursquare.com/iceberg"
    # Places not refreshed by Foursquare for this many days are dropped (0 = keep all).
    FOURSQUARE_MAX_AGE_DAYS: int = 1095
    # A city's places are read once (about 45 s) and reused for this long.
    FOURSQUARE_CACHE_SECONDS: int = 3600

    # --- Yellow Pages proxy (tools/yellow_pages.py) ----------------------------
    # Yellow Pages sits behind Cloudflare, which refuses requests from cloud
    # provider IP addresses such as AWS (HTTP 403). A US residential proxy URL,
    # e.g. http://user:password@host:port, sends only the Yellow Pages search
    # requests through it. Empty means connect directly (fine on a laptop).
    YELLOW_PAGES_PROXY_URL: Optional[str] = None
    # Tries per page when a proxy is set: a rotating proxy usually gives a
    # fresh address on each try, so one blocked address isn't the end.
    YELLOW_PAGES_PROXY_ATTEMPTS: int = 3

    # --- Lead extraction ---------------------------------------------------------
    # "ai": one model call per batch turns evidence into leads (checks the
    # specialty, finds decision makers, writes notes); falls back to "rules"
    # if the model fails. "rules": no model at all (zero AI cost), leads are
    # built from the scraped phone/email/website alone.
    LEAD_EXTRACTION_MODE: Literal["ai", "rules"] = "ai"

    # --- Web scraping fallback chain ------------------------------------------
    # Hard cap on how many engines the fallback chain will try for a single
    # URL (requests -> scrapling -> crawl4ai -> playwright). Prevents a
    # pathological URL from looping through engines indefinitely.
    SCRAPER_MAX_ATTEMPTS: int = 4
    SCRAPER_REQUEST_TIMEOUT_SECONDS: int = 10
    PLAYWRIGHT_TIMEOUT_MS: int = 15000

    # --- V2 run speed ----------------------------------------------------------
    # Discovery queries run this many at a time.
    DISCOVERY_CONCURRENCY: int = 6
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
    # Free within their monthly allowance; set the paid rate if you exceed it.
    TAVILY_COST_PER_SEARCH: float = 0.0
    BRAVE_COST_PER_SEARCH: float = 0.0

    # --- Lead Hub hand-off -------------------------------------------------------
    # Base URL of the Lead Hub REST API (leadhubexport). Each run's leads are
    # POSTed to its /webScrapingLeads endpoint; this service no longer writes
    # to the database itself. Empty = results are only returned to the caller.
    LEAD_HUB_API_URL: Optional[str] = None
    LEAD_HUB_TIMEOUT_SECONDS: int = 60

    # --- Debugging ---------------------------------------------------------------
    DEBUG_MODE: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
