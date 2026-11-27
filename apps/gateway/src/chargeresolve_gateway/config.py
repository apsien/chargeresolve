"""Route and pricing configuration (config/gateway/), and each tenant's gateway settings
(config/merchants/<id>/gateway.yaml), validated when the gateway starts."""

from decimal import Decimal
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

Effort = Literal["low", "medium", "high", "xhigh", "max"]
PlatformName = Literal["anthropic", "bedrock", "voyage"]
RouteKind = Literal["generate", "embed", "rerank"]

# What each platform serves: Claude via the Messages API (the Anthropic API or Bedrock), or
# Voyage embeddings and reranking.
PLATFORM_KINDS: dict[PlatformName, frozenset[RouteKind]] = {
    "anthropic": frozenset({"generate"}),
    "bedrock": frozenset({"generate"}),
    "voyage": frozenset({"embed", "rerank"}),
}


class _Config(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Target(_Config):
    platform: PlatformName
    model: str
    effort: Effort | None = None


class Route(_Config):
    kind: RouteKind = "generate"
    primary: Target
    fallbacks: list[Target] = []
    timeout_s: float = Field(gt=0)
    ttft_timeout_s: float | None = Field(default=None, gt=0)
    max_tokens: int | None = Field(default=None, gt=0)  # generate routes
    dimensions: int | None = Field(default=None, gt=0)  # embed routes
    max_attempts: int = Field(default=2, ge=1)

    @property
    def targets(self) -> list[Target]:
        return [self.primary, *self.fallbacks]

    @model_validator(mode="after")
    def _fits_kind(self) -> Self:
        wrong = [t.platform for t in self.targets if self.kind not in PLATFORM_KINDS[t.platform]]
        if wrong:
            raise ValueError(f"Platforms {wrong} do not serve {self.kind} routes")
        if self.kind == "generate" and self.max_tokens is None:
            raise ValueError("generate routes need max_tokens")
        if self.kind == "embed":
            if self.dimensions is None:
                raise ValueError("embed routes need dimensions")
            # Vectors from another model would not match the ones already stored.
            if self.fallbacks:
                raise ValueError("embed routes cannot have fallbacks")
        return self


class LongContextPrice(_Config):
    threshold_tokens: int = Field(gt=0)
    input: Decimal
    output: Decimal
    cache_read: Decimal


class ModelPrice(_Config):
    input: Decimal
    output: Decimal = Decimal(0)
    cache_read: Decimal = Decimal(0)
    long_context: LongContextPrice | None = None


class Pricing(_Config):
    cache_write_multipliers: dict[Literal["5m", "1h"], Decimal]
    models: dict[str, ModelPrice]


class GatewayConfig(_Config):
    routes: dict[str, Route]
    pricing: Pricing

    @model_validator(mode="after")
    def _every_model_is_priced(self) -> Self:
        unpriced = {
            target.model
            for route in self.routes.values()
            for target in route.targets
            if target.model not in self.pricing.models
        }
        if unpriced:
            raise ValueError(f"Models without prices: {sorted(unpriced)}")
        return self


def load_config(routes_file: Path, pricing_file: Path) -> GatewayConfig:
    routes = yaml.safe_load(routes_file.read_text())["routes"]
    pricing = yaml.safe_load(pricing_file.read_text())
    return GatewayConfig.model_validate({"routes": routes, "pricing": pricing})


class Budget(_Config):
    """Spending in US dollars per period. Soft: a warning; hard: calls are refused."""

    soft_usd: Decimal | None = Field(default=None, gt=0)
    hard_usd: Decimal | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _soft_below_hard(self) -> Self:
        if self.soft_usd and self.hard_usd and self.soft_usd >= self.hard_usd:
            raise ValueError("soft_usd must be below hard_usd")
        return self


class Budgets(_Config):
    daily: Budget = Budget()  # the UTC day
    monthly: Budget = Budget()  # the UTC calendar month
    per_dispute: Budget = Budget()  # all the calls that name one dispute, ever


class TenantSettings(_Config):
    """A tenant's gateway settings: the gateway serves only tenants that have them."""

    budgets: Budgets
    calls_per_minute: int = Field(default=600, gt=0)
    # Routes replaced for this tenant, for example to use other models; same names and kinds.
    routes: dict[str, Route] = {}


def load_tenants(tenants_dir: Path, config: GatewayConfig) -> dict[str, TenantSettings]:
    """Every tenant's settings (config/merchants/<id>/gateway.yaml), checked against the
    routes and prices."""
    tenants = {}
    for path in sorted(tenants_dir.glob("*/gateway.yaml")):
        settings = TenantSettings.model_validate(yaml.safe_load(path.read_text()) or {})
        for name, route in settings.routes.items():
            default = config.routes.get(name)
            if default is None or default.kind != route.kind:
                raise ValueError(f"{path}: no {route.kind} route {name!r} to replace")
            unpriced = sorted(
                {t.model for t in route.targets if t.model not in config.pricing.models}
            )
            if unpriced:
                raise ValueError(f"{path}: models without prices: {unpriced}")
        tenants[path.parent.name] = settings
    return tenants
