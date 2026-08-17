"""v6's load-bearing claim: a tool call reaches the browser's map.

Geocoders are stubbed — these tests are about the MCP↔map wiring, not about
address quality, which v5-chatbot's own tests cover for the shared logic this
module was vendored from (see v6/geocoding.py's module docstring).
"""

from __future__ import annotations

import asyncio

import pytest

from v6.models import Coordinates, PlaceCandidate
from v6 import mcp_server
from v6.session_bus import SessionBus


def _candidate(cid: str, title: str, lat: float, lng: float) -> PlaceCandidate:
    return PlaceCandidate(
        id=cid,
        title=title,
        address="تهران، ولیعصر",
        coordinates=Coordinates(lat=lat, lng=lng),
        source="parsimap",
    )


@pytest.fixture
def bus(monkeypatch) -> SessionBus:
    """A clean bus per test; the module-level one is process-wide."""
    fresh = SessionBus()
    monkeypatch.setattr(mcp_server, "bus", fresh)
    return fresh


@pytest.fixture
def stub_search(monkeypatch):
    def _install(candidates: list[PlaceCandidate]) -> None:
        async def fake(address: str, city: str, *a, **k):
            return candidates

        monkeypatch.setattr(mcp_server, "search_addresses", fake)

    return _install


async def _drain(bus: SessionBus, session_id: str, count: int) -> list[dict]:
    """Take the next `count` events the browser would receive."""
    events: list[dict] = []
    stream = bus.subscribe(session_id)
    for _ in range(count):
        events.append(await asyncio.wait_for(stream.__anext__(), timeout=1))
    return events


def test_search_publishes_candidates_to_the_map(bus, stub_search):
    stub_search([_candidate("a", "میدان ونک", 35.7, 51.4)])

    async def scenario():
        result = await mcp_server.search_address(
            session_id="s1", city="تهران", address="میدان ونک", role="source"
        )
        return result, await _drain(bus, "s1", 1)

    result, (event,) = asyncio.run(scenario())

    assert result["ok"] is True
    assert result["candidates"][0]["id"] == "a"
    # The agent is handed a speakable label, never bare coordinates.
    assert "lat" not in result["candidates"][0]

    assert event["type"] == "candidates"
    assert event["role"] == "source"
    # The map, unlike the agent, does get coordinates — that is the whole point.
    assert (event["candidates"][0]["lat"], event["candidates"][0]["lng"]) == (35.7, 51.4)


def test_unknown_city_is_refused_before_geocoding(bus, monkeypatch):
    called = False

    async def fake(*a, **k):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(mcp_server, "search_addresses", fake)

    result = asyncio.run(
        mcp_server.search_address(session_id="s1", city="نامعلوم", address="یک جایی")
    )

    assert result["ok"] is False and result["reason"] == "unknown_city"
    assert called is False, "a wrong city must not reach the geocoder"


def test_not_found_asks_for_another_clue(bus, stub_search):
    stub_search([])
    result = asyncio.run(
        mcp_server.search_address(session_id="s1", city="تهران", address="جای ناموجود")
    )
    assert result["ok"] is False and result["reason"] == "not_found"
    assert result["say"]


def test_selecting_both_ends_draws_a_route(bus, stub_search, monkeypatch):
    source = _candidate("src", "میدان ونک", 35.70, 51.40)
    dest = _candidate("dst", "میدان آزادی", 35.69, 51.33)

    async def fake_route(a, b):
        return [a.coordinates, Coordinates(lat=35.695, lng=51.37), b.coordinates]

    monkeypatch.setattr(mcp_server, "route_path", fake_route)

    async def scenario():
        stub_search([source])
        await mcp_server.search_address(
            session_id="s2", city="تهران", address="ونک", role="source"
        )
        picked = await mcp_server.select_candidate(
            session_id="s2", candidate_id="src", role="source"
        )

        stub_search([dest])
        await mcp_server.search_address(
            session_id="s2", city="تهران", address="آزادی", role="destination"
        )
        done = await mcp_server.select_candidate(
            session_id="s2", candidate_id="dst", role="destination"
        )
        return picked, done, await _drain(bus, "s2", 4)

    picked, done, events = asyncio.run(scenario())

    assert picked["route_ready"] is False, "one end locked is not a route"
    assert done["route_ready"] is True

    kinds = [e["type"] for e in events]
    assert kinds == ["candidates", "selected", "candidates", "selected"] or "route" in kinds

    # The route is published after both ends lock.
    route = asyncio.run(_drain(bus, "s2", 1))[0]
    assert route["type"] == "route"
    assert len(route["path"]) == 3


def test_stale_candidate_id_is_rejected(bus, stub_search):
    async def scenario():
        stub_search([_candidate("first", "میدان ونک", 35.7, 51.4)])
        await mcp_server.search_address(session_id="s3", city="تهران", address="ونک")

        # A second search supersedes the first; the old id must not still confirm.
        stub_search([_candidate("second", "میدان آزادی", 35.69, 51.33)])
        await mcp_server.search_address(session_id="s3", city="تهران", address="آزادی")

        return await mcp_server.select_candidate(session_id="s3", candidate_id="first")

    result = asyncio.run(scenario())
    assert result["ok"] is False and result["reason"] == "unknown_candidate"


def test_events_before_the_browser_attaches_are_replayed(bus, stub_search):
    """Zoip can call a tool before the map socket is up; nothing may be lost."""
    stub_search([_candidate("a", "میدان ونک", 35.7, 51.4)])

    async def scenario():
        await mcp_server.search_address(session_id="late", city="تهران", address="ونک")
        return await _drain(bus, "late", 1)

    (event,) = asyncio.run(scenario())
    assert event["type"] == "candidates"


def test_browser_alias_and_zoip_jti_share_one_session():
    session_bus = SessionBus()
    session_bus.register("zoip-jti", aliases=["browser-id", "map:browser-id"])

    async def scenario():
        await session_bus.publish("map:browser-id", {"type": "linked"})
        return await _drain(session_bus, "zoip-jti", 1)

    assert asyncio.run(scenario()) == [{"type": "linked"}]


def test_complete_ride_publishes_the_terminal_result(bus):
    source = _candidate("src", "میدان ونک", 35.70, 51.40)
    destination = _candidate("dst", "میدان آزادی", 35.69, 51.33)
    bus.remember_candidates("done", [source], "تهران")
    bus.lock("done", "source", source)
    bus.lock("done", "destination", destination)

    async def scenario():
        result = await mcp_server.complete_ride(session_id="done", accepted=True)
        return result, await _drain(bus, "done", 1)

    result, (event,) = asyncio.run(scenario())
    assert result["ok"] is True and result["accepted"] is True
    assert event["type"] == "completed" and event["accepted"] is True
    assert event["source"] and event["destination"]


def test_complete_ride_refuses_an_incomplete_route(bus):
    result = asyncio.run(mcp_server.complete_ride(session_id="incomplete", accepted=True))
    assert result["ok"] is False and result["reason"] == "route_incomplete"
