"""Copies the model API keys from .env into the account's shared Secrets Manager entry, which
every environment reads, without printing them or passing them through Terraform's state
(make aws-api-keys; again whenever a key changes).

    uv run python infra/terraform/put_api_keys.py
"""

import json
import subprocess
import sys

from dotenv import dotenv_values

KEYS = {"ANTHROPIC_API_KEY": "anthropic_api_key", "VOYAGE_API_KEY": "voyage_api_key"}


def main() -> None:
    values = dotenv_values(".env")
    missing = [name for name in KEYS if not values.get(name)]
    if missing:
        sys.exit(f"Missing in .env: {', '.join(missing)}")
    secret = json.dumps({key: values[name] for name, key in KEYS.items()})
    subprocess.run(
        [
            "aws",
            "secretsmanager",
            "put-secret-value",
            "--secret-id",
            "chargeresolve/shared/api-keys",
            "--secret-string",
            "file:///dev/stdin",
            "--query",
            "Name",
            "--output",
            "text",
        ],
        input=secret.encode(),
        check=True,
    )


if __name__ == "__main__":
    main()
