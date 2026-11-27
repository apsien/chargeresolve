from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """STRIPE_TEST_SECRET_KEY: the Stripe merchant's test-mode secret key (sk_test_...), which
    you add to .env; a live key is refused. STRIPE_MCP_TOKENS: the MCP server's bearer token
    for that merchant, as JSON ({"larkfield-outdoor-stripe": "..."})."""

    model_config = SettingsConfigDict(env_prefix="STRIPE_", env_file=".env", extra="ignore")

    test_secret_key: SecretStr | None = None
    mcp_tokens: dict[str, str] = {}
    merchant: str = "larkfield-outdoor-stripe"  # the one merchant whose payments are in Stripe
