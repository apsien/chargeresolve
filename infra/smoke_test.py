"""Checks a deployed environment works, through its public addresses (make aws-smoke; the
deploy workflows after each deploy). No model calls.

    uv run python infra/smoke_test.py <environment> '<urls as JSON>'

The urls are Terraform's `urls` output. The demo users' password is read from Secrets Manager
with the AWS CLI's credentials, never printed. Checks, in order:
- the API's and the console's health, and Grafana's;
- signing in as `sam` through the console and Keycloak's sign-in form, as a person does;
- the console's queue, listing the merchant's disputes (the seed's, recorded by make aws-up);
- the API refusing a request without a token.
"""

import html
import json
import re
import subprocess
import sys
from collections.abc import Callable

import httpx2

MERCHANT = "larkfield-outdoor"
FORM_ACTION = re.compile(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"')


def secret(environment: str, name: str, key: str) -> str:
    value = subprocess.run(
        [
            "aws",
            "secretsmanager",
            "get-secret-value",
            "--secret-id",
            f"chargeresolve/{environment}/{name}",
            "--query",
            "SecretString",
            "--output",
            "text",
        ],
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    return str(json.loads(value)[key])


def check_health(urls: dict[str, str]) -> None:
    api = httpx2.get(f"{urls['api']}/healthz", timeout=10)
    assert api.status_code == 200, ("api", api.status_code)
    console = httpx2.get(f"{urls['web']}/auth/failed", timeout=10)
    assert console.status_code == 200, ("console", console.status_code)
    grafana = httpx2.get(f"{urls['api']}/grafana/api/health", timeout=10)
    assert grafana.status_code == 200, ("grafana", grafana.status_code)


def check_refused_without_token(urls: dict[str, str]) -> None:
    response = httpx2.get(f"{urls['api']}/me", timeout=10)
    assert response.status_code == 401, response.status_code


def sign_in(urls: dict[str, str], user: str, password: str) -> httpx2.Client:
    """A browser-like client signed in to the console: the console sends it to Keycloak, whose
    form it fills in, and Keycloak sends it back with the code the console exchanges."""
    client = httpx2.Client(follow_redirects=True, timeout=30)
    page = client.get(f"{urls['web']}/console/{MERCHANT}")
    found = FORM_ACTION.search(page.text)
    assert found, f"no sign-in form at {page.url}"
    done = client.post(html.unescape(found.group(1)), data={"username": user, "password": password})
    assert done.status_code == 200, (done.status_code, str(done.url))
    assert str(done.url).startswith(f"{urls['web']}/console/{MERCHANT}"), str(done.url)
    return client


def check_console(urls: dict[str, str], password: str) -> None:
    client = sign_in(urls, "sam", password)
    try:
        queue = client.get(f"{urls['web']}/console/{MERCHANT}?show=all")
        assert queue.status_code == 200, queue.status_code
        assert "Sam Rivera" in queue.text, "not signed in as sam"
        disputes = set(re.findall(r'data-dispute="(dp_\d+)"', queue.text))
        assert len(disputes) >= 30, f"{len(disputes)} disputes in the queue"
    finally:
        client.close()


def main() -> int:
    environment, urls = sys.argv[1], json.loads(sys.argv[2])
    password = secret(environment, "demo-users", "password")
    checks: list[tuple[str, Callable[[], None]]] = [
        ("health (API, console, Grafana)", lambda: check_health(urls)),
        ("the API refuses a request without a token", lambda: check_refused_without_token(urls)),
        ("sam signs in, and the queue lists the disputes", lambda: check_console(urls, password)),
    ]
    failed = False
    for name, check in checks:
        try:
            check()
            print(f"ok    {name}")
        except Exception as exc:  # each check's failure is reported, and the rest still run
            failed = True
            print(f"FAIL  {name}: {exc!r}")
    print("Smoke test failed." if failed else f"Smoke test passed: {urls['web']}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
