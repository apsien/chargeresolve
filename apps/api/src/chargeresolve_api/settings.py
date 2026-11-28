from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Who issues the console's sign-in tokens (Keycloak locally, `make up`), the audience
    they must name, and Temporal, for decisions through each dispute's workflow. The rest
    (the gateway, the database, the MCP servers) is each merchant's wiring, as for the
    command line (chargeresolve_agents.settings)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    console_issuer: str = "http://localhost:8181/realms/chargeresolve"
    console_audience: str = "chargeresolve-api"
    temporal_address: str = "localhost:7243"
