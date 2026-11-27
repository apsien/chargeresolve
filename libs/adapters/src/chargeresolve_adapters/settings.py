from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Where the merchant systems' MCP servers are, and the tokens to call them with: the same
    STORE_MCP_TOKENS, PROCESSOR_MCP_TOKENS, CARRIER_MCP_TOKENS, SUPPORT_MCP_TOKENS, and
    STRIPE_MCP_TOKENS in .env that the servers check."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    store_url: str = "http://localhost:8102"
    processor_url: str = "http://localhost:8103"
    carrier_url: str = "http://localhost:8104"
    support_url: str = "http://localhost:8105"
    stripe_url: str = "http://localhost:8106"  # the Stripe bridge
    store_mcp_tokens: dict[str, SecretStr] = {}  # store -> token
    processor_mcp_tokens: dict[str, SecretStr] = {}  # merchant -> token
    carrier_mcp_tokens: dict[str, SecretStr] = {}  # merchant -> token (its carrier account)
    support_mcp_tokens: dict[str, SecretStr] = {}  # merchant -> token
    stripe_mcp_tokens: dict[str, SecretStr] = {}  # merchant -> token
    mcp_pins_dir: Path = Path("config/mcp")
