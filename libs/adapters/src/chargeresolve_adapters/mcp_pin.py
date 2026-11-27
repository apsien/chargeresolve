"""Shows how an MCP server's tools differ from their reviewed copy, and with --write makes
the live tools the reviewed copy (`make mcp-pin`, `make mcp-pin WRITE=1`).

python -m chargeresolve_adapters.mcp_pin [--server store|processor|carrier|support|stripe]
    [--write]

Read the differences before writing: the descriptions are what the model reads, and the
schemas what it may send and gets back. Each server is the one at STORE_URL, PROCESSOR_URL,
CARRIER_URL, SUPPORT_URL, or STRIPE_URL (the Stripe bridge), called with the sample
merchant's token from STORE_MCP_TOKENS, PROCESSOR_MCP_TOKENS, CARRIER_MCP_TOKENS,
SUPPORT_MCP_TOKENS, or STRIPE_MCP_TOKENS (the Stripe merchant's). Without --server, all five.
"""

import argparse
import asyncio
import difflib
import json
import sys
from pathlib import Path

import httpx2
from pydantic import SecretStr

from chargeresolve_adapters.mcp import McpTools, differences, load_pins, pinned_form
from chargeresolve_adapters.settings import Settings

MERCHANT = "larkfield-outdoor"
STRIPE_MERCHANT = "larkfield-outdoor-stripe"
STORE = "outdoor"
SERVERS = ("store", "processor", "carrier", "support", "stripe")


async def pin(server: str, settings: Settings, write: bool) -> None:
    url, tokens, key = {
        "store": (settings.store_url, settings.store_mcp_tokens, STORE),
        "processor": (settings.processor_url, settings.processor_mcp_tokens, MERCHANT),
        "carrier": (settings.carrier_url, settings.carrier_mcp_tokens, MERCHANT),
        "support": (settings.support_url, settings.support_mcp_tokens, MERCHANT),
        "stripe": (settings.stripe_url, settings.stripe_mcp_tokens, STRIPE_MERCHANT),
    }[server]
    token: SecretStr | None = tokens.get(key)
    if token is None:
        sys.exit(f"{server.upper()}_MCP_TOKENS has no token for {key!r}")
    path = settings.mcp_pins_dir / f"{server}.json"
    pins = load_pins(path) if path.exists() else {}

    async with httpx2.AsyncClient(
        base_url=url, headers={"Authorization": f"Bearer {token.get_secret_value()}"}, timeout=10
    ) as http:
        listed = await McpTools(http, "/mcp/", pins, server).list_tools()

    found = differences(pins, listed)
    if not found:
        print(f"{path}: the server's {len(listed)} tools are as reviewed.")
        return
    live = {tool.name: pinned_form(tool) for tool in listed}
    for name, what in sorted(found.items()):
        print(f"{server} {name}: {what}")
        before = json.dumps(pins.get(name, {}), indent=2, sort_keys=True).splitlines()
        after = json.dumps(live.get(name, {}), indent=2, sort_keys=True).splitlines()
        sys.stdout.writelines(
            line + "\n"
            for line in difflib.unified_diff(before, after, "reviewed", "live", n=2, lineterm="")
        )
    if write:
        _write(path, server, [live[name] for name in sorted(live)])
        print(f"Wrote {path}: review the change in git before committing it.")
    else:
        print("Nothing written: with --write (make mcp-pin WRITE=1) the live tools are pinned.")


def _write(path: Path, server: str, tools: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "server": server,
        "note": "The reviewed copy of the server's MCP tools (make mcp-pin). Review changes.",
        "tools": tools,
    }
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", choices=SERVERS)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    for server in [args.server] if args.server else SERVERS:
        await pin(server, settings, args.write)


if __name__ == "__main__":
    asyncio.run(main())
