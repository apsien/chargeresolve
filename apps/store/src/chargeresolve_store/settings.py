from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="STORE_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://chargeresolve:chargeresolve@localhost:5442/store"
    # The MCP server's bearer tokens: store -> token, as JSON in STORE_MCP_TOKENS. None set:
    # no MCP server.
    mcp_tokens: dict[str, str] = {}

    # Fault injection, for testing how ChargeResolve handles an unreliable system.
    fault_latency_ms: int = 0
    fault_error_rate: float = 0.0
