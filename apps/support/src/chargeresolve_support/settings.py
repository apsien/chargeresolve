from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SUPPORT_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://chargeresolve:chargeresolve@localhost:5442/support"
    # The MCP server's bearer tokens: merchant -> token, as JSON in SUPPORT_MCP_TOKENS. None
    # set: no MCP server.
    mcp_tokens: dict[str, str] = {}
