from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CARRIER_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://chargeresolve:chargeresolve@localhost:5442/carrier"
    # The MCP server's bearer tokens: merchant -> token, as JSON in CARRIER_MCP_TOKENS: each
    # merchant's account with the carrier. None set: no MCP server.
    mcp_tokens: dict[str, str] = {}
