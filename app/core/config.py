from functools import lru_cache

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Define the patterns as a list of strings
CORS_PATTERNS = [
    r"https://(.*\.)?club-vanta\.com",  # Subdomains and main domain
    r"http://192\.168\.\d+\.\d+(:\d+)?",  # Local LAN IP addresses with optional ports
    # Cloudflare Pages (any subdomain like 'fix-branch.velvet-f1x.pages.dev')
    r"https://([^/]+\.)?velvet-f1x\.pages\.dev",
]

# Join them into one string: "pattern1|pattern2"
ALLOWED_DOMAINS_REGEX = "|".join(CORS_PATTERNS)


class Settings(BaseSettings):
    """
    All configuration is read from environment variables (set in devenv.nix
    for local dev, and by scripts/deploy.sh from OCI Vault in production).
    Pydantic will raise a clear error on startup if any required field is missing.
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # ── Database ──────────────────────────────────────────────────────────────

    # Full SQLAlchemy connection string, e.g.
    # postgresql+psycopg://postgres:password@localhost:5432/alter_event_tracker
    database_url: str

    # ── JWT ───────────────────────────────────────────────────────────────────

    # Random secret used to sign and verify tokens. Must be kept private -
    # anyone who knows this value can forge valid tokens.
    # Generate with: openssl rand -hex 32
    jwt_signing_key: str

    # Signing algorithm. HS256 (HMAC-SHA256) is a symmetric algorithm -
    # the same key is used to both sign and verify.
    algorithm: str = "HS256"

    # How long a token stays valid after it is issued.
    # After this window the token is rejected and the user must log in again.
    access_token_expire_minutes: int = 720

    # ── App meta ──────────────────────────────────────────────────────────────

    # Displayed in the OpenAPI docs title and health check response.
    app_name: str = "Alter Event Tracker"

    # Port uvicorn listens on. Referenced in the dev-backend devenv script.
    backend_port: int = 8000

    # When True, SQLAlchemy logs every SQL statement to stdout.
    # Never enable in production.
    debug: bool = False

    # When True, output JSON logs (for CloudWatch/production).
    # When False, output pretty console logs (for local development).
    json_logs: bool = False

    # Minimum log level. Valid values: DEBUG, INFO, WARNING, ERROR.
    log_level: str = "INFO"

    # ── Mazmo External API ────────────────────────────────────────────────────

    # Base URL of the Mazmo API. Extracted here so it can be overridden in
    # tests or if Mazmo ever changes their domain.
    mazmo_base_url: str = "https://api.mazmo.net"

    # Maximum number of user IDs sent per /users request.
    # Keeps query strings short enough to avoid 414 URI Too Long errors.
    mazmo_user_batch_size: int = 30

    # Maximum number of /users batch requests in flight at once. Refreshing
    # every guest can mean dozens of batches; firing them all together
    # risks rate limiting from Mazmo's CDN/WAF.
    mazmo_max_concurrent_requests: int = 4

    # Timeout in seconds for outbound HTTP calls to Mazmo.
    # If Mazmo doesn't respond within this window the request is aborted.
    mazmo_request_timeout: float = 15.0

    # -- Photon geocoding API -----------------------------------------------------

    # Base URL of the Photon search endpoint used for the meetup address search.
    photon_base_url: str = "https://photon.komoot.io/api"

    # Timeout in seconds for outbound HTTP calls to Photon. The address search
    # is interactive, so a slow provider fails fast instead of hanging the form.
    photon_request_timeout: float = 5.0

    # -- Open-Meteo weather API ---------------------------------------------------

    # Base URL of the Open-Meteo historical forecast API used for meetup weather.
    open_meteo_base_url: str = "https://historical-forecast-api.open-meteo.com/v1/forecast"

    # Timeout in seconds for outbound HTTP calls to Open-Meteo. Inline fetches
    # run inside a PATCH, so a slow provider fails fast and the worker retries.
    open_meteo_request_timeout: float = 5.0

    # -- Public site ---------------------------------------------------------------

    # Slug of the one organization whose alters GET /public/alters exposes
    # (env PUBLIC_ALTERS_ORG_SLUG). Unset means the public endpoint answers 404.
    public_alters_org_slug: str | None = None

    # -- Web push (VAPID) ------------------------------------------------------------

    # Public half of the VAPID key pair (base64url, uncompressed P-256 point).
    # The browser needs it to subscribe. Unset means web push is off.
    vapid_public_key: str | None = None

    # Private half (base64url PKCS8 DER). Never logged: SecretStr hides it from repr.
    # Unset means web push is off. Both keys must be set and match.
    vapid_private_key: SecretStr | None = None

    # Contact the push services can use for this sender (a URL or a mailto: address).
    vapid_subject: str = "https://club-vanta.com"

    @field_validator("vapid_public_key", "vapid_private_key", mode="before")
    @classmethod
    def _blank_vapid_key_is_none(cls, value: object) -> object:
        """docker compose passes "" when the variable is empty: that means not set."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    # -- API tokens ------------------------------------------------------------------

    # Request header that carries the client IP, for the IP filter of API tokens.
    # Production sets CF-Connecting-IP (docker-compose.yml): the only way in is the
    # Cloudflare Tunnel, so request.client.host is always the cloudflared container.
    # Unset (dev and tests) means request.client.host; unset with json_logs (production)
    # makes every token with an IP filter fail closed.
    client_ip_header: str | None = None

    # Quotas of each API token, in units per fixed 5-minute window (token scopes spec 10).
    api_token_rate_general: int = 1200
    api_token_rate_external: int = 30
    api_token_rate_verify: int = 30

    @field_validator("client_ip_header", mode="before")
    @classmethod
    def _blank_header_is_none(cls, value: object) -> object:
        """docker compose passes "" when the variable is empty: that means not set."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    # A regex of the allowed domains
    allowed_domains_regex: str = ALLOWED_DOMAINS_REGEX


@lru_cache
def get_settings() -> Settings:
    """Cached singleton - avoids re-reading env on every request."""
    # call-arg is a false positive
    # pydantic-settings reads them from the environment, not from the constructor.
    return Settings()  # type: ignore[call-arg]
