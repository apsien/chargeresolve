from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """The gateway to call models through, the merchant the CLI works for, and the database
    for the runs and their checkpoints. The MCP servers' addresses and tokens are the
    adapters' settings (STORE_URL, PROCESSOR_URL, STORE_MCP_TOKENS, PROCESSOR_MCP_TOKENS)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    gateway_url: str = "http://localhost:8101"
    gateway_api_key: SecretStr | None = None
    merchant: str = "larkfield-outdoor"
    store: str = "outdoor"  # the merchant's store, whose token is in STORE_MCP_TOKENS
    database_url: str = (
        "postgresql+psycopg://chargeresolve:chargeresolve@localhost:5442/chargeresolve"
    )
    # agents.yaml: the minimum sets of agents; requirements.yaml: what the rules check;
    # networks/: the networks' rules, for retrieval
    rules_dir: Path = Path("config/rules")
    # Temporal (make up), for `decide` through the dispute's workflow and `workflow`
    temporal_address: str = "localhost:7243"
