"""Sets up Umami, the site analytics: its admin's password and ChargeResolve's website, with a
fixed id that the web app is given (CHARGERESOLVE_ANALYTICS_WEBSITE_ID). Run by `make up`
locally and `make aws-up` on AWS; does nothing that's already done, so an Umami restored from
an export is left as it is, except for the website's domain, a label in Umami's dashboard,
which follows the web app's address when that changes.

    uv run python infra/analytics_setup.py <Umami's address> <website id> <the web app's address>

UMAMI_ADMIN_PASSWORD: the admin's password (default: Umami's own, `umami`, kept locally); a
first start's default is changed to it.
"""

import os
import sys
import time
from urllib.parse import urlsplit

import httpx2

DEFAULT_PASSWORD = "umami"
START_WAIT_S = 180


def wait_until_up(umami: str) -> None:
    deadline = time.monotonic() + START_WAIT_S
    while True:
        try:
            if httpx2.get(f"{umami}/api/heartbeat", timeout=5).status_code == 200:
                return
        except httpx2.TransportError:
            pass
        if time.monotonic() > deadline:
            sys.exit(f"Umami isn't up at {umami} after {START_WAIT_S} s")
        time.sleep(3)


def login(umami: str, password: str) -> str | None:
    response = httpx2.post(
        f"{umami}/api/auth/login", json={"username": "admin", "password": password}, timeout=10
    )
    if response.status_code != 200:
        return None
    return str(response.json()["token"])


def signed_in(umami: str, password: str) -> dict[str, str]:
    """The admin's auth header; on a first start, after changing the default password."""
    token = login(umami, password)
    if token is None and password != DEFAULT_PASSWORD:
        default = login(umami, DEFAULT_PASSWORD)
        if default is not None:
            httpx2.post(
                f"{umami}/api/me/password",
                headers={"Authorization": f"Bearer {default}"},
                json={"currentPassword": DEFAULT_PASSWORD, "newPassword": password},
                timeout=10,
            ).raise_for_status()
            token = login(umami, password)
    if token is None:
        sys.exit("Can't sign in to Umami as admin with its password")
    return {"Authorization": f"Bearer {token}"}


def ensure_website(umami: str, auth: dict[str, str], website_id: str, site: str) -> bool:
    """Creates the website unless it's there, or moves it to the site's domain; True if it was
    created."""
    response = httpx2.get(
        f"{umami}/api/websites", headers=auth, params={"pageSize": 100}, timeout=10
    )
    response.raise_for_status()
    domain = urlsplit(site).hostname
    website = next((w for w in response.json()["data"] if w["id"] == website_id), None)
    if website:
        if website["domain"] != domain:
            httpx2.post(
                f"{umami}/api/websites/{website_id}",
                headers=auth,
                json={"name": website["name"], "domain": domain},
                timeout=10,
            ).raise_for_status()
            print(f"Analytics: ChargeResolve's website moved to {domain} in Umami")
        return False
    httpx2.post(
        f"{umami}/api/websites",
        headers=auth,
        json={"id": website_id, "name": "ChargeResolve", "domain": domain},
        timeout=10,
    ).raise_for_status()
    return True


def main() -> None:
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    umami, website_id, site = sys.argv[1].rstrip("/"), sys.argv[2], sys.argv[3]
    wait_until_up(umami)
    auth = signed_in(umami, os.environ.get("UMAMI_ADMIN_PASSWORD") or DEFAULT_PASSWORD)
    created = ensure_website(umami, auth, website_id, site)
    print(f"Analytics: ChargeResolve's website {'added' if created else 'is there'} in Umami")


if __name__ == "__main__":
    main()
