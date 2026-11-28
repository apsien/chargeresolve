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
    # How long the issuer takes to decide a submission, in seconds (ISSUER_DELAY_S): weeks
    # in operation, 2 minutes locally; the dispute is under_review meanwhile.
    issuer_delay_s: float = Field(default=120, ge=0, validation_alias="ISSUER_DELAY_S")
    # The reason codes whose lost first round the processor reopens for one more response
    # (as JSON in SECOND_ROUND_REASON_CODES), due this many days after the decision.
    second_round_reason_codes: list[str] = Field(
        default=["product_not_received", "credit_not_processed"],
        validation_alias="SECOND_ROUND_REASON_CODES",
    )
    second_round_days: int = Field(default=7, ge=1, validation_alias="SECOND_ROUND_DAYS")
