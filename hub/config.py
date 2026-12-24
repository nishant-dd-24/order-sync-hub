from datetime import date
from typing import Literal, Self

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# What .env.example holds. Live mode refuses to start with any of these.
DEMO = {
    "hub_token": "dev-hub-token",
    "n8n_encryption_key": "dev-n8n-encryption-key",
    "dashboard_password": "",
    "shopify_shop": "mock-shopify:8001",
    "shopify_client_id": "mock-client-id",
    "shopify_client_secret": "mock-client-secret",
    "shopify_location_id": "1",
    "erp_base_url": "http://mock-erp:8002",
    "erp_token": "mock-erp-token",
    "erp_webhook_secret": "mock-erp-webhook-secret",
}
DEMO_DATABASE_PASSWORD = "dev-postgres-password"


class Settings(BaseSettings):
    """Settings come from the environment, then from .env."""

    # .env also holds values that only Compose reads. An error message must not repeat a secret.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    sync_mode: Literal["mock", "live"]
    database_url: str
    hub_token: str
    dashboard_password: str = ""
    n8n_encryption_key: str = ""  # not used by the hub, only checked
    orders_since: date

    shopify_shop: str
    shopify_client_id: str
    shopify_client_secret: str
    shopify_location_id: int
    erp_base_url: str
    erp_token: str
    erp_webhook_secret: str
    erp_database: str = ""  # Odoo asks for it only if it serves several

    max_attempts: int = 3
    backoff_base_seconds: float = 0.5
    backoff_cap_seconds: float = 600
    lease_seconds: float = 60  # longer than three calls of 5 s to connect and 15 s to answer
    settle_seconds: float = 5
    count_interval_seconds: float = 15
    drift_recheck_seconds: float = 1
    worker_threads: int = 4
    n8n_alert_url: str = ""  # empty switches alerts off
    n8n_webhook_url: str = "http://localhost:5678/"  # where people reach n8n's forms
    alert_quiet_seconds: float = 3
    slack_webhook_url: str = ""
    payload_days: int = 30

    @property
    def shopify_url(self) -> str:
        return f"{'https' if self.sync_mode == 'live' else 'http'}://{self.shopify_shop}"

    @model_validator(mode="after")
    def refuse_demo_values_in_live_mode(self) -> Self:
        if self.sync_mode == "live":
            left = [name.upper() for name, demo in DEMO.items() if str(getattr(self, name)) == demo]
            if DEMO_DATABASE_PASSWORD in self.database_url:
                left.append("DATABASE_URL")
            if left:
                raise ValueError(f"SYNC_MODE=live needs real values for {', '.join(left)}")
        return self
