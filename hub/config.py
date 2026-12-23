from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings come from the environment, then from .env."""

    # .env also holds values that only Compose reads.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
