"""Checks ChargeResolve's images (make check-images, after make images; DESIGN.md section 12):
each runs as a non-root user, has a health check (the worker, the one-off tasks' migrate, and
the observability configuration have no HTTP port, so none) and its version, holds no .env
file or key, sets no secret in its environment, and can start its code. Prints each image's
result; exits 1 if any fails.

    uv run python infra/docker/check_images.py gateway store processor ... web observability
"""

import json
import re
import subprocess
import sys

# How each image's code is started, short of serving: its imports, or the web server's file.
STARTS = {
    "gateway": ["python", "-c", "import chargeresolve_gateway.main"],
    "store": ["python", "-c", "import chargeresolve_store.main"],
    "processor": ["python", "-c", "import chargeresolve_processor.main"],
    "carrier": ["python", "-c", "import chargeresolve_carrier.main"],
    "support": ["python", "-c", "import chargeresolve_support.main"],
    "stripe": ["python", "-c", "import chargeresolve_stripe.main"],
    "api": ["python", "-c", "import chargeresolve_api.main"],
    "worker": ["python", "-c", "import chargeresolve_worker.__main__"],
    "migrate": ["alembic", "-c", "libs/db/alembic.ini", "heads"],
    "web": ["node", "-e", "require('fs').accessSync('server.js')"],
    # Not a service: its files, which it copies for the operations task, and the copy's sed.
    "observability": [
        "sh",
        "-c",
        "test -f /observability/prometheus/rules/alerts.yml"
        " && test -f /observability/grafana/dashboards/disputes.json && command -v sed",
    ],
}
# No server: one runs workflows, one the one-off tasks, one copies configuration and exits.
NO_HEALTH_CHECK = {"worker", "migrate", "observability"}
SECRET_NAME = re.compile(r"(KEY|SECRET|PASSWORD|TOKEN)=", re.IGNORECASE)
# The official Python image's: the ID of the public key Python's releases are signed with.
NOT_SECRET = {"GPG_KEY"}
# Files that must not be in an image: env files and keys, outside the installed packages
# (which ship public CA certificates).
FORBIDDEN = (
    r"find /app /home -xdev \( -path '*/.venv' -o -path '*/node_modules' \) -prune -o"
    r" \( -name '.env' -o -name '.env.*' -o -name '*.pem' -o -name '*.key' \) -print 2>/dev/null"
)


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, check=False)


def check(name: str) -> list[str]:
    image = f"chargeresolve-{name}:local"
    inspected = run("docker", "image", "inspect", image)
    if inspected.returncode != 0:
        return [f"{image} not found: run `make images`"]
    config = json.loads(inspected.stdout)[0]["Config"]
    problems = []
    if config.get("User") in (None, "", "root", "0"):
        problems.append("runs as root")
    if name not in NO_HEALTH_CHECK and not config.get("Healthcheck"):
        problems.append("has no health check")
    if (config.get("Labels") or {}).get("org.opencontainers.image.version") in (None, ""):
        problems.append("has no version label")
    names = [e.split("=", 1)[0] for e in config.get("Env") or [] if SECRET_NAME.search(e)]
    secrets = [n for n in names if n not in NOT_SECRET]
    if secrets:
        problems.append(f"sets {', '.join(secrets)} in its environment")
    found = run("docker", "run", "--rm", "--entrypoint", "sh", image, "-c", FORBIDDEN)
    if found.stdout.strip():
        problems.append(f"holds {found.stdout.split()}")
    who = run("docker", "run", "--rm", "--entrypoint", "id", image, "-u")
    if who.stdout.strip() == "0":
        problems.append("its user is root")
    started = run(
        "docker", "run", "--rm", "--entrypoint", STARTS[name][0], image, *STARTS[name][1:]
    )
    if started.returncode != 0:
        problems.append(f"doesn't start: {started.stderr.strip().splitlines()[-1:]}")
    return problems


def main(names: list[str]) -> int:
    failed = False
    for name in names:
        problems = check(name)
        failed = failed or bool(problems)
        print(f"chargeresolve-{name}: {'; '.join(problems) if problems else 'ok'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
