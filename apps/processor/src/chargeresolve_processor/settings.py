from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PROCESSOR_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://chargeresolve:chargeresolve@localhost:5442/processor"
    # The MCP server's bearer tokens: merchant -> token, as JSON in PROCESSOR_MCP_TOKENS. None
    # set: no MCP server.
    mcp_tokens: dict[str, str] = {}
    # The share of the issuer's decisions that are flipped (issuer.py), as ISSUER_NOISE.
    issuer_noise: float = Field(default=0.1, ge=0, le=1, validation_alias="ISSUER_NOISE")
