"""Token usage and its cost."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from chargeresolve_gateway.config import LongContextPrice, ModelPrice, Pricing

MILLION = Decimal(1_000_000)
MICRO_DOLLAR = Decimal("0.000001")


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    cache_read_tokens: int = 0

    @classmethod
    def from_api(cls, usage: dict[str, Any]) -> "Usage":
        """Build from a Messages API `usage` object."""
        written = usage.get("cache_creation_input_tokens") or 0
        by_ttl = usage.get("cache_creation") or {}
        write_1h = by_ttl.get("ephemeral_1h_input_tokens") or 0
        return cls(
            input_tokens=usage.get("input_tokens") or 0,
            output_tokens=usage.get("output_tokens") or 0,
            cache_write_5m_tokens=written - write_1h,
            cache_write_1h_tokens=write_1h,
            cache_read_tokens=usage.get("cache_read_input_tokens") or 0,
        )

    @property
    def cache_creation_input_tokens(self) -> int:
        return self.cache_write_5m_tokens + self.cache_write_1h_tokens

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_creation_input_tokens + self.cache_read_tokens


def cost_usd(pricing: Pricing, model: str, usage: Usage) -> Decimal:
    price = pricing.models[model]
    rates: ModelPrice | LongContextPrice = price
    if price.long_context and usage.prompt_tokens > price.long_context.threshold_tokens:
        rates = price.long_context
    multipliers = pricing.cache_write_multipliers
    total = (
        usage.input_tokens * rates.input
        + usage.output_tokens * rates.output
        + usage.cache_write_5m_tokens * rates.input * multipliers["5m"]
        + usage.cache_write_1h_tokens * rates.input * multipliers["1h"]
        + usage.cache_read_tokens * rates.cache_read
    )
    return (total / MILLION).quantize(MICRO_DOLLAR)
