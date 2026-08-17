"""v6 — expose Persian address resolution to Zoip as MCP tools.

Zoip (https://api.zoipai.com) runs STT, the LLM, TTS and turn-taking. The only
thing it cannot do is resolve a spoken Persian address to a point on an
Iranian map, so that stays here: this module is a thin MCP wrapper around
`geocoding.py`, a standalone module vendored from v5-chatbot/backend/maps.py
so v6 has no runtime dependency on the v5 project.

    Browser ──widget.js──► Zoip ──MCP/streamable_http──► this server ──► geocoding.py

Register it with Zoip once it is reachable over HTTPS:

    POST https://api.zoipai.com/api/v1/mcp-servers
         {"name": "snapp-maps", "server_url": "https://<host>/mcp",
          "transport_type": "streamable_http",
          "auth_method": "bearer", "auth_value": "<MCP_AUTH_TOKEN>"}
    POST https://api.zoipai.com/agents/{agent_id}/mcp-servers

Zoip's `tool` frame to the browser carries only {name, status} — never the tool
result — so coordinates cannot reach the map through Zoip. Every tool here
therefore also publishes what it resolved to `session_bus`, which the browser
reads over our own WebSocket. That is the one genuinely new piece of plumbing
v6 needs; see `app.py`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any, Literal

from dotenv import load_dotenv
from mcp.server import MCPServer
from pydantic import Field

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
load_dotenv(ROOT / ".env.local", override=True)

from v6.geocoding import (  # noqa: E402
    canonical_city,
    local_label,
    route_path,
    search_addresses,
    spoken_label,
)
from v6.models import PlaceCandidate  # noqa: E402

from v6.session_bus import bus  # noqa: E402

# How many candidates the agent is offered. Zoip reads these aloud, so a long
# list costs real conversation time; v5 settled on three for the same reason.
MAX_CANDIDATES = 3

mcp: MCPServer = MCPServer(
    name="snapp-maps",
    version="0.1.0",
    instructions=(
        "Complete a Persian Snapp ride booking from source to destination. "
        "The caller name starts with `map:`; copy the value after `map:` "
        "unchanged into `session_id` on every tool call. First call "
        "search_address for the source, read only each option's `spoken` text, "
        "and call select_candidate after the passenger chooses. Repeat for the "
        "destination. After both are selected, summarize the trip, ask whether "
        "to register it, and always call complete_ride with their answer. Never "
        "read `label`, provider names, ids, or raw coordinates aloud."
    ),
)


def _as_option(candidate: PlaceCandidate, city: str) -> dict[str, Any]:
    """One candidate, in the shape the voice agent should reason about."""
    return {
        "id": candidate.id,
        # What the agent says out loud: city stripped, abbreviations expanded,
        # digits and symbols rewritten so TTS pronounces them as Persian words.
        "spoken": spoken_label(candidate, city),
        # What the map UI prints next to the pin.
        "label": local_label(candidate, city),
        "provider": candidate.source,
    }


@mcp.tool(
    description=(
        "Resolve a spoken Persian address to ranked map candidates. Returns at "
        "most three options; read their `spoken` values to the passenger and "
        "ask which one is right."
    )
)
async def search_address(
    session_id: Annotated[str, Field(description="Zoip session id for this call")],
    city: Annotated[str, Field(description="Persian city name, e.g. تهران")],
    address: Annotated[str, Field(description="Address exactly as the passenger said it")],
    role: Annotated[Literal["source", "destination"], Field(description="Which end of the trip")] = "source",
) -> dict[str, Any]:
    resolved_city = canonical_city(city)
    if not resolved_city:
        # Do not guess the city: the geocoders filter candidates by distance
        # from a known city centre, so a wrong city silently returns wrong pins.
        return {
            "ok": False,
            "reason": "unknown_city",
            "say": "شهر رو متوجه نشدم. لطفاً اسم شهر رو دوباره بگید.",
        }

    candidates = await search_addresses(address, resolved_city)
    if not candidates:
        return {
            "ok": False,
            "reason": "not_found",
            "say": "این آدرس رو پیدا نکردم. می‌تونید یک نشونه نزدیکش بگید؟",
        }

    options = [_as_option(c, resolved_city) for c in candidates[:MAX_CANDIDATES]]
    # The browser draws every option now, so the passenger sees the choices
    # while the agent is still reading them out.
    await bus.publish(
        session_id,
        {
            "type": "candidates",
            "role": role,
            "city": resolved_city,
            "candidates": [
                {**opt, "lat": c.coordinates.lat, "lng": c.coordinates.lng}
                for opt, c in zip(options, candidates[:MAX_CANDIDATES])
            ],
        },
    )
    bus.remember_candidates(session_id, candidates[:MAX_CANDIDATES], resolved_city)
    return {"ok": True, "city": resolved_city, "candidates": options}


@mcp.tool(
    description=(
        "Lock in the candidate the passenger chose, by its id from "
        "search_address. Call this before asking about the other end of the trip."
    )
)
async def select_candidate(
    session_id: Annotated[str, Field(description="Zoip session id for this call")],
    candidate_id: Annotated[str, Field(description="`id` of the chosen candidate")],
    role: Annotated[Literal["source", "destination"], Field(description="Which end of the trip")] = "source",
) -> dict[str, Any]:
    chosen = bus.candidate(session_id, candidate_id)
    if chosen is None:
        # The agent hallucinated an id, or the passenger is answering about a
        # search that has already been superseded.
        return {
            "ok": False,
            "reason": "unknown_candidate",
            "say": "کدوم گزینه رو می‌گید؟ لطفاً دوباره انتخاب کنید.",
        }

    city = bus.city(session_id)
    bus.lock(session_id, role, chosen)
    await bus.publish(
        session_id,
        {
            "type": "selected",
            "role": role,
            "id": chosen.id,
            "label": local_label(chosen, city),
            "provider": chosen.source,
            "lat": chosen.coordinates.lat,
            "lng": chosen.coordinates.lng,
        },
    )

    # Once both ends are locked, draw the road route the passenger just agreed to.
    source, destination = bus.locked(session_id)
    if source and destination:
        path = await route_path(source, destination)
        await bus.publish(
            session_id,
            {
                "type": "route",
                "path": [{"lat": p.lat, "lng": p.lng} for p in path],
            },
        )

    return {
        "ok": True,
        "role": role,
        "confirmed": spoken_label(chosen, city),
        "route_ready": bool(source and destination),
    }


@mcp.tool(
    description=(
        "Finish the ride flow after both source and destination are selected. "
        "Call exactly once with the passenger's answer to the final registration question."
    )
)
async def complete_ride(
    session_id: Annotated[str, Field(description="Same call id used for the address tools")],
    accepted: Annotated[bool, Field(description="True if the passenger approved registering the ride")],
) -> dict[str, Any]:
    source, destination = bus.locked(session_id)
    if not source or not destination:
        return {
            "ok": False,
            "reason": "route_incomplete",
            "say": "هنوز مبدأ و مقصد کامل مشخص نشده.",
        }
    city = bus.city(session_id)
    await bus.publish(
        session_id,
        {
            "type": "completed",
            "accepted": accepted,
            "source": local_label(source, city),
            "destination": local_label(destination, city),
        },
    )
    return {
        "ok": True,
        "accepted": accepted,
        "say": (
            "سفر ثبت شد. به‌زودی راننده مشخص می‌شه."
            if accepted
            else "باشه، سفر ثبت نشد."
        ),
    }


def build_app():
    """The Starlette app Zoip connects to, mounted at /mcp."""
    return mcp.streamable_http_app(
        # Zoip holds no session between tool calls of its own, and our state
        # lives in session_bus keyed by Zoip's session_id, so per-connection
        # MCP state would only get in the way.
        stateless_http=True,
        json_response=True,
        host=os.getenv("MCP_HOST", "127.0.0.1"),
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(build_app(), host="0.0.0.0", port=int(os.getenv("MCP_PORT", "8010")))
