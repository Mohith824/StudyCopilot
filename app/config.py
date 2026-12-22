"""Application settings loaded from environment variables or a local .env file."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "StudyPilot"
    app_version: str = "0.1.0"
    app_description: str = "A student productivity assistant backend."
    mongodb_uri: str | None = None
    mongodb_db_name: str = "studypilot"

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")


settings = Settings()
