"""Settings from the environment (``crm/.env.example`` lists them all)."""

from __future__ import annotations

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app import ratelimit


class Settings(BaseSettings):
    """Every switch of the CRM API. The feature flags are ON by default."""

    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True)

    # The database: a plain PostgreSQL. ``app.pgrest`` serves it in-process.
    database_url: str = Field(default="postgresql://localhost/crm", alias="CRM_DATABASE_URL")
    database_pool: int = Field(default=10, ge=1, le=100, alias="CRM_DATABASE_POOL")
    # Not a supported setup and not in .env.example: the tests talk to a PostgREST stub
    # over HTTP through these two. The schema has no row-level security, so never put a
    # public PostgREST in front of it.
    postgrest_url: str = Field(default="", alias="CRM_POSTGREST_URL")
    postgrest_key: str = Field(default="", alias="CRM_POSTGREST_KEY")

    # The owner's numeric Telegram id: founder decisions carry it as ``actor_tg``.
    founder_tg_id: int = Field(default=0, alias="FOUNDER_TG_ID")
    # Team / test accounts, comma-separated: never leads, never archived.
    crm_team_tg_ids_raw: str = Field(default="", alias="CRM_TEAM_TG_IDS")

    # ``name:sha256hex:scope|scope`` entries, comma-separated (app.crm_keys): the first
    # key of a fresh install. The rest are issued into the table crm_api_keys.
    crm_keys: str = Field(default="", alias="CRM_KEYS")

    crm_api: bool = Field(default=True, alias="CRM_API")
    crm_write: bool = Field(default=True, alias="CRM_WRITE")
    crm_contacts: bool = Field(default=True, alias="CRM_CONTACTS")
    crm_accompaniment: bool = Field(default=True, alias="CRM_ACCOMPANIMENT")
    crm_agent_api_enabled: bool = Field(default=True, alias="CRM_AGENT_API_ENABLED")
    crm_person_reads: bool = Field(default=True, alias="CRM_PERSON_READS")
    crm_linker_enabled: bool = Field(default=True, alias="CRM_LINKER_ENABLED")
    # GC of unreferenced people: ``crm_gc`` does not check the DB kill switch, so off.
    crm_linker_gc_enabled: bool = Field(default=False, alias="CRM_LINKER_GC_ENABLED")
    # Needs a payment provider plugged in (app.crm_payment_links), so off.
    crm_payment_links: bool = Field(default=False, alias="CRM_PAYMENT_LINKS")

    trusted_proxy_ips: str = Field(default="", alias="TRUSTED_PROXY_IPS")

    # The CRM screen (crm/ui): the folder to serve, and the one owner key the server
    # adds to its requests. Empty password = the screen is off.
    ui_dir: str = Field(default="", alias="CRM_UI_DIR")
    ui_password: str = Field(default="", alias="CRM_UI_PASSWORD")
    ui_key: str = Field(default="", alias="CRM_UI_KEY")

    # The public read-only demo (app.public_demo): the screen without a password and one
    # published crm:read key. Starts only on the demo seed. Never for a real CRM.
    public_demo: bool = Field(default=False, alias="CRM_PUBLIC_DEMO")
    public_demo_key: str = Field(default="", alias="CRM_PUBLIC_DEMO_KEY")
    public_demo_url: str = Field(default="", alias="CRM_PUBLIC_DEMO_URL")
    public_demo_dir: str = Field(default="", alias="CRM_PUBLIC_DEMO_DIR")

    @field_validator("trusted_proxy_ips")
    @classmethod
    def _check_trusted_proxy_ips(cls, value: str) -> str:
        """A typo in the list stops the start, never a silent wrong client IP."""
        ratelimit.parse_trusted_proxies(value)
        return value

    @property
    def crm_team_tg_ids(self) -> frozenset[int]:
        """The team ids; a non-numeric entry is ignored."""
        return frozenset(int(c) for raw in self.crm_team_tg_ids_raw.split(",")
                         if (c := raw.strip()).isdigit())


settings = Settings()
ratelimit.configure_trusted_proxies(settings.trusted_proxy_ips)
ratelimit.configure_public_demo(settings.public_demo)
