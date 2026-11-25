from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = (
        "postgresql+psycopg://chargeresolve:chargeresolve@localhost:5442/chargeresolve"
    )
    redis_url: str = "redis://localhost:6389/0"
    routes_file: Path = Path("config/gateway/routes.yaml")
    pricing_file: Path = Path("config/gateway/pricing.yaml")
    tenants_dir: Path = Path("config/merchants")  # each merchant's gateway.yaml
    # The key ChargeResolve's services send (Authorization: Bearer); the gateway won't start
    # without one. The same GATEWAY_API_KEY in .env is read by the agents.
    gateway_api_key: SecretStr | None = None

    @field_validator("gateway_api_key", "bedrock_region", mode="before")
    @classmethod
    def _empty_is_missing(cls, value: object) -> object:
        return None if value == "" else value

    # Read from .env here because uvicorn does not export .env into the environment.
    anthropic_api_key: SecretStr | None = None
    voyage_api_key: SecretStr | None = None
    # Bedrock is used only with a region; without one, routes skip their Bedrock targets.
    # Credentials come from the standard AWS chain: the task's role in AWS; locally, the
    # temporary credentials of `aws login` exported into the environment.
    bedrock_region: str | None = None
    # Load tests only: simulated platforms answer in place of every real one, so no
    # model is called and nothing is paid (platforms/simulated.py). Never on otherwise.
    simulated_platforms: bool = False
