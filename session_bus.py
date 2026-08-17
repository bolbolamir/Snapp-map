"""Per-call state, and the bridge from MCP tool calls to the browser's map.

Zoip tells the browser only that a tool is `running` or `done` — the frame is
`{type, name, status}` with no arguments and no result. So the widget can never
learn where to drop a pin. This bus closes that gap: the MCP tools publish what
they resolved, and the browser subscribes over our own WebSocket, joined on the
`session_id` the widget already has from Zoip's session response.

State is in-process and per-call, which is right for a spike but is the first
thing to replace (with Redis, keyed the same way) if v6 ever runs on more than
one worker — Zoip's tool call and the browser's WebSocket would otherwise land
on different processes.
"""

from __future__ import annotations

import asyncio
from typing import Any

from v6.models import PlaceCandidate


class _Session:
    """Everything one phone call needs to remember."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.city: str = ""
        # Candidates from the most recent search, by id: `select_candidate`
        # resolves against these rather than trusting coordinates from the LLM.
        self.candidates: dict[str, PlaceCandidate] = {}
        self.source: PlaceCandidate | None = None
        self.destination: PlaceCandidate | None = None
        # Events published before the browser attached, replayed on connect so
        # a slow map socket does not lose the first search.
        self.backlog: list[dict[str, Any]] = []
        self.attached = False


class SessionBus:
    def __init__(self) -> None:
        self._sessions: dict[str, _Session] = {}
        # Zoip may expose the same call as its JWT jti or as the caller name
        # supplied while minting. Both resolve to one canonical browser state.
        self._aliases: dict[str, str] = {}

    @staticmethod
    def _clean_id(session_id: str) -> str:
        value = session_id.strip()
        return value[4:] if value.startswith("map:") else value

    def register(self, session_id: str, aliases: list[str] | None = None) -> str:
        """Create one canonical call state and attach any Zoip-visible aliases."""
        canonical = self._clean_id(session_id)
        if not canonical:
            raise ValueError("session_id must not be empty")
        self._sessions.setdefault(canonical, _Session())
        self._aliases[canonical] = canonical
        for alias in aliases or []:
            clean = self._clean_id(alias)
            if clean:
                self._aliases[clean] = canonical
        return canonical

    def resolve(self, session_id: str) -> str:
        """Resolve a tool-supplied id to the browser call it belongs to.

        The explicit jti/caller-name mapping is the normal path. The single
        attached-call fallback keeps local development usable with a Zoip
        agent that has not yet refreshed its MCP instructions; it never guesses
        when multiple calls are active.
        """
        clean = self._clean_id(session_id)
        if clean in self._aliases:
            return self._aliases[clean]
        attached = [key for key, value in self._sessions.items() if value.attached]
        if len(attached) == 1:
            self._aliases[clean] = attached[0]
            return attached[0]
        return self.register(clean)

    def _session(self, session_id: str) -> _Session:
        canonical = self.resolve(session_id)
        return self._sessions[canonical]

    async def publish(self, session_id: str, event: dict[str, Any]) -> None:
        """Send one map event to the browser, buffering if it is not listening yet."""
        session = self._session(session_id)
        if session.attached:
            await session.queue.put(event)
        else:
            session.backlog.append(event)

    async def subscribe(self, session_id: str):
        """Yield map events for a call until the browser goes away."""
        session = self._session(session_id)
        session.attached = True
        for event in session.backlog:
            await session.queue.put(event)
        session.backlog.clear()
        while True:
            yield await session.queue.get()

    def remember_candidates(
        self, session_id: str, candidates: list[PlaceCandidate], city: str
    ) -> None:
        session = self._session(session_id)
        session.city = city
        # Replace rather than accumulate: a new search means the old options
        # are stale, and reusing their ids would confirm the wrong pin.
        session.candidates = {c.id: c for c in candidates}

    def candidate(self, session_id: str, candidate_id: str) -> PlaceCandidate | None:
        return self._session(session_id).candidates.get(candidate_id)

    def city(self, session_id: str) -> str:
        return self._session(session_id).city

    def lock(self, session_id: str, role: str, candidate: PlaceCandidate) -> None:
        session = self._session(session_id)
        if role == "destination":
            session.destination = candidate
        else:
            session.source = candidate

    def locked(self, session_id: str) -> tuple[PlaceCandidate | None, PlaceCandidate | None]:
        session = self._session(session_id)
        return session.source, session.destination

    def drop(self, session_id: str) -> None:
        canonical = self.resolve(session_id)
        self._sessions.pop(canonical, None)
        self._aliases = {
            alias: target
            for alias, target in self._aliases.items()
            if target != canonical
        }


bus = SessionBus()
