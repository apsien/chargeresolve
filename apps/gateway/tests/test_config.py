from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from chargeresolve_gateway.config import load_config

CONFIG_DIR = Path(__file__).parents[3] / "config" / "gateway"


def test_repository_config_loads() -> None:
    config = load_config(CONFIG_DIR / "routes.yaml", CONFIG_DIR / "pricing.yaml")

    assert set(config.routes) == {
        "smoke",
        "supervisor",
        "evidence",
        "assessor",
        "writer",
        "reviewer",
        "judge",
        "rules_embed",
        "rules_rerank",
    }
    assert config.routes["rules_embed"].kind == "embed"
    assert config.routes["rules_rerank"].kind == "rerank"
    assert config.routes["smoke"].primary.model == "claude-haiku-5-5"
    assert config.routes["writer"].primary.model == "claude-sonnet-5-5"
    assert config.routes["judge"].primary.model == "claude-opus-5-5"


def _write_routes(tmp_path: Path, route: dict[str, object]) -> Path:
    path = tmp_path / "routes.yaml"
    path.write_text(yaml.safe_dump({"routes": {"r": route}}))
    return path


ROUTE = {
    "primary": {"platform": "anthropic", "model": "claude-haiku-5-5"},
    "timeout_s": 5,
    "max_tokens": 100,
}


def test_unpriced_model_is_rejected(tmp_path: Path) -> None:
    routes = _write_routes(tmp_path, {**ROUTE, "primary": {"platform": "anthropic", "model": "x"}})

    with pytest.raises(ValidationError, match="Models without prices"):
        load_config(routes, CONFIG_DIR / "pricing.yaml")


@pytest.mark.parametrize(
    "change",
    [
        {"primary": {"platform": "openai", "model": "claude-haiku-5-5"}},
        {"timeout_s": 0},
        {"unexpected": True},
        {"primary": {"platform": "anthropic", "model": "claude-haiku-5-5", "effort": "huge"}},
    ],
)
def test_invalid_route_is_rejected(tmp_path: Path, change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        load_config(_write_routes(tmp_path, {**ROUTE, **change}), CONFIG_DIR / "pricing.yaml")


EMBED_ROUTE = {
    "kind": "embed",
    "primary": {"platform": "voyage", "model": "voyage-4"},
    "dimensions": 1024,
    "timeout_s": 5,
}


@pytest.mark.parametrize(
    ("route", "error"),
    [
        ({**ROUTE, "max_tokens": None}, "generate routes need max_tokens"),
        ({**EMBED_ROUTE, "dimensions": None}, "embed routes need dimensions"),
        ({**EMBED_ROUTE, "fallbacks": [EMBED_ROUTE["primary"]]}, "cannot have fallbacks"),
        ({**ROUTE, "kind": "embed", "dimensions": 8}, "do not serve embed routes"),
        ({**EMBED_ROUTE, "kind": "generate", "max_tokens": 10}, "do not serve generate routes"),
    ],
)
def test_route_must_fit_its_kind(tmp_path: Path, route: dict[str, object], error: str) -> None:
    with pytest.raises(ValidationError, match=error):
        load_config(_write_routes(tmp_path, route), CONFIG_DIR / "pricing.yaml")
