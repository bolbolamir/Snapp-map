"""Register this MCP server with Zoip and attach it to the agent.

    python -m v6.register_with_zoip --server-url https://<public-host>/mcp

Needs ZOIP_EMAIL / ZOIP_PASSWORD (panel login, used for /auth/login) and
ZOIP_AGENT_ID in .env.local. `--auth-value` is the bearer token Zoip will send
back to us on every tool call; it must match MCP_AUTH_TOKEN on our side.

Zoip's own panel can do all of this by hand — this script exists so the wiring
is reproducible and reviewable, and so the exact payloads are written down.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
load_dotenv(ROOT / ".env.local", override=True)

API = os.getenv("ZOIP_API_BASE", "https://api.zoipai.com")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server-url", required=True, help="Public https URL of our /mcp endpoint")
    parser.add_argument("--name", default="snapp-maps")
    parser.add_argument("--auth-value", default=os.getenv("MCP_AUTH_TOKEN", ""))
    args = parser.parse_args()

    email, password = os.getenv("ZOIP_EMAIL"), os.getenv("ZOIP_PASSWORD")
    agent_id = os.getenv("ZOIP_AGENT_ID")
    if not (email and password and agent_id):
        print("set ZOIP_EMAIL, ZOIP_PASSWORD and ZOIP_AGENT_ID in .env.local", file=sys.stderr)
        return 2

    async with httpx.AsyncClient(base_url=API, timeout=30, follow_redirects=True) as client:
        login = await client.post("/auth/login", json={"email": email, "password": password})
        login.raise_for_status()
        token = login.json().get("access_token")
        headers = {"Authorization": f"Bearer {token}"}

        created = await client.post(
            "/api/v1/mcp-servers",
            headers=headers,
            json={
                "name": args.name,
                "description": "Persian address resolution and routing for Snapp rides",
                "transport_type": "streamable_http",
                "server_url": args.server_url,
                "auth_method": "bearer" if args.auth_value else "none",
                "auth_value": args.auth_value or None,
                "is_enabled": True,
            },
        )
        created.raise_for_status()
        server = created.json()
        print(f"registered mcp server {server['id']}")

        # Zoip probes the URL itself; a failure here is almost always our
        # tunnel or auth, not the tool code.
        check = await client.post(
            f"/api/v1/mcp-servers/{server['id']}/check-reachability", headers=headers
        )
        print("reachability:", check.status_code, check.text[:300])

        attached = await client.post(
            f"/agents/{agent_id}/mcp-servers",
            headers=headers,
            json={"mcp_server_id": server["id"]},
        )
        print("attach:", attached.status_code, attached.text[:300])

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
