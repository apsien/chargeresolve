"""One short call through the running gateway, on the smoke route, for the sample merchant
(`make smoke-llm`). Calls the real model: well under a cent. The call is metered in the
database like any other.

python -m chargeresolve_gateway.smoke
"""

import sys

import httpx2
from pydantic_settings import BaseSettings, SettingsConfigDict

from chargeresolve_gateway.settings import Settings

MERCHANT = "larkfield-outdoor"
QUESTION = "In one short sentence: what is a chargeback?"


class Caller(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    gateway_url: str = "http://localhost:8101"


def main() -> None:
    key = Settings().gateway_api_key
    if key is None:
        sys.exit("GATEWAY_API_KEY is not set in .env")
    body = {
        "route": "smoke",
        "tenant_id": MERCHANT,
        "request": {"messages": [{"role": "user", "content": QUESTION}]},
    }
    response = httpx2.post(
        f"{Caller().gateway_url}/v1/generate",
        json=body,
        headers={"Authorization": f"Bearer {key.get_secret_value()}"},
        timeout=60,
    )
    data = response.json()
    if response.status_code != 200:
        sys.exit(f"The gateway refused ({response.status_code}): {data}")
    text = " ".join(b["text"] for b in data["message"]["content"] if b["type"] == "text")
    print(text.strip())
    print(f"{data['model']} on {data['platform']}, ${data['cost_usd']}, {data['latency_ms']} ms")


if __name__ == "__main__":
    main()
