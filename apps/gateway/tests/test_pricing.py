from decimal import Decimal

from gateway_fakes import make_config

from chargeresolve_gateway.config import LongContextPrice, ModelPrice, Pricing
from chargeresolve_gateway.pricing import Usage, cost_usd


def test_usage_from_api_splits_cache_writes_by_duration() -> None:
    usage = Usage.from_api(
        {
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_creation_input_tokens": 300,
            "cache_read_input_tokens": 2000,
            "cache_creation": {"ephemeral_5m_input_tokens": 200, "ephemeral_1h_input_tokens": 100},
        }
    )

    assert (usage.cache_write_5m_tokens, usage.cache_write_1h_tokens) == (200, 100)
    assert usage.cache_creation_input_tokens == 300
    assert usage.prompt_tokens == 2310


def test_usage_from_api_tolerates_missing_and_null_fields() -> None:
    usage = Usage.from_api({"input_tokens": 7, "cache_read_input_tokens": None})

    assert usage == Usage(input_tokens=7)


def test_cost_includes_cache_writes_and_reads() -> None:
    pricing = make_config().pricing  # $1 input, $2 output, $0.1 cache read per million
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_write_5m_tokens=1_000_000,
        cache_write_1h_tokens=1_000_000,
        cache_read_tokens=1_000_000,
    )

    # 1 + 2 + 1.25 + 2 + 0.1
    assert cost_usd(pricing, "model-a", usage) == Decimal("6.350000")


def test_long_context_rates_apply_above_threshold() -> None:
    pricing = Pricing(
        cache_write_multipliers={"5m": Decimal("1.25"), "1h": Decimal(2)},
        models={
            "m": ModelPrice(
                input=Decimal("0.10"),
                output=Decimal("0.50"),
                cache_read=Decimal("0.01"),
                long_context=LongContextPrice(
                    threshold_tokens=100_000,
                    input=Decimal("0.50"),
                    output=Decimal("2.50"),
                    cache_read=Decimal("0.05"),
                ),
            )
        },
    )

    small = cost_usd(pricing, "m", Usage(input_tokens=100_000, output_tokens=1000))
    large = cost_usd(pricing, "m", Usage(input_tokens=100_010, output_tokens=1000))

    assert small == Decimal("0.010500")
    assert large == Decimal("0.052505")
