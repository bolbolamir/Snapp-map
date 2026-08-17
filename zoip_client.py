"""A direct client for Zoip's voice API — no widget, no browser required.

The bundled `widget.js` is only one consumer of the platform. Underneath it are
two plain HTTP/WebSocket calls, and this module speaks them itself:

    POST {api_base}/public/v1/web-channel/session   → {token, ws_url, ...}
    WS   {ws_url}?token={token}                     ⇄ audio + control frames

Verified against the live service on 2026-08-16.

Wire format
-----------
Binary frames are bare Opus packets, 48 kHz mono, 20 ms (960 samples) per
packet, ~32 kbps — in both directions, with no container and no length prefix.
Text frames are JSON control messages:

    server → client   {"type":"transcript","role":"ai"|"caller",
                       "text":str,"final":bool}
                      {"type":"tool","name":str,"status":str}
                      {"type":"interrupt"}
    client → server   {"type":"ping"} {"type":"mute"}
                      {"type":"interrupt"} {"type":"hangup"}

Two things the browser does implicitly that a server-side client must do by
hand, both discovered the hard way:

* **`Origin` must be sent on the WebSocket upgrade**, not just on the session
  POST. Without it ZRelay answers 403 even with a valid token, because the
  token is bound to the origin it was minted for.
* **The token expires 60 seconds after minting**, so connect immediately;
  never cache one.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import websockets

SESSION_PATH = "/public/v1/web-channel/session"

# Opus, as ZRelay expects it. These are not tunable: they are what the service
# encodes and decodes, mirrored from the widget's AudioEncoder config.
SAMPLE_RATE = 48_000
CHANNELS = 1
FRAME_SAMPLES = 960  # 20 ms
BITRATE = 32_000


class ZoipError(RuntimeError):
    """A session could not be minted, or the socket was refused."""


@dataclass
class ZoipSession:
    """What Zoip hands back before a call starts."""

    token: str
    ws_url: str
    agent_name: str = ""
    webrtc_offer_url: str = ""
    ice_servers: list[dict[str, Any]] = field(default_factory=list)
    # Zoip uses the JWT id (`jti`) as the stable id of this web-channel call.
    # The browser and our MCP tools both use it to address the same map state.
    session_id: str = ""

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> ZoipSession:
        token = payload["token"]
        return cls(
            token=token,
            ws_url=payload["ws_url"],
            agent_name=payload.get("agent_name", ""),
            webrtc_offer_url=payload.get("webrtc_offer_url", ""),
            ice_servers=payload.get("ice_servers", []),
            session_id=_token_session_id(token),
        )


def _token_session_id(token: str) -> str:
    """Read Zoip's non-secret JWT id without treating the token as verified.

    The token itself is still only trusted by Zoip. We only need its `jti` as
    an opaque correlation key between two browser connections created from the
    same server response. If Zoip ever stops issuing JWTs, callers can fall
    back to the browser-provided id registered in :mod:`session_bus`.
    """
    try:
        encoded = token.split(".", 2)[1]
        encoded += "=" * (-len(encoded) % 4)
        claims = json.loads(base64.urlsafe_b64decode(encoded))
    except (IndexError, ValueError, UnicodeDecodeError, binascii.Error, json.JSONDecodeError):
        return ""
    for key in ("session_id", "sessionId", "jti"):
        value = claims.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


async def mint_session(
    agent_key: str,
    origin: str,
    api_base: str = "https://api.zoipai.com",
    caller_name: str = "",
    caller_email: str = "",
) -> ZoipSession:
    """Ask Zoip for a short-lived call token.

    `origin` must be an origin allow-listed for this agent in the Zoip panel;
    it is echoed into the token and re-checked on the WebSocket upgrade.
    """
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        response = await client.post(
            f"{api_base.rstrip('/')}{SESSION_PATH}",
            headers={"Content-Type": "application/json", "Origin": origin},
            json={
                "agent_key": agent_key,
                "caller_name": caller_name,
                "caller_email": caller_email,
            },
        )
    if response.status_code != 200:
        detail = ""
        try:
            body = response.json()
            detail = f" {body.get('error_code', '')} {body.get('detail', '')}".strip()
        except ValueError:
            detail = response.text[:200]
        # WEB_ORIGIN_BLOCKED here means the panel's allowed-domains list does
        # not contain `origin` — it is a config problem, not a code one.
        raise ZoipError(f"session request failed ({response.status_code}){' ' + detail}")
    return ZoipSession.parse(response.json())


class ZoipCall:
    """One live call: Opus in, Opus out, JSON control both ways."""

    def __init__(self, session: ZoipSession, origin: str) -> None:
        self._session = session
        self._origin = origin
        self._ws: websockets.ClientConnection | None = None

    async def __aenter__(self) -> ZoipCall:
        url = f"{self._session.ws_url}?token={self._session.token}"
        try:
            self._ws = await websockets.connect(
                url,
                # Required: ZRelay validates it against the token's `origin`.
                # `origin=` is supported by both websockets 13.x (our pinned
                # runtime) and newer releases; the headers keyword was renamed
                # and made the live relay fail despite passing mocked tests.
                origin=self._origin,
                open_timeout=15,
                max_size=None,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced as one error type
            raise ZoipError(f"websocket refused: {type(exc).__name__}: {exc}") from exc
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    @property
    def ws(self) -> websockets.ClientConnection:
        if self._ws is None:
            raise ZoipError("call is not connected")
        return self._ws

    async def send_audio(self, opus_packet: bytes) -> None:
        """Push one 20 ms Opus packet from the caller's microphone."""
        await self.ws.send(opus_packet)

    async def send_control(self, message: dict[str, Any]) -> None:
        await self.ws.send(json.dumps(message))

    async def interrupt(self) -> None:
        """Cut the agent off mid-sentence (barge-in)."""
        await self.send_control({"type": "interrupt"})

    async def hangup(self) -> None:
        await self.send_control({"type": "hangup"})

    async def keepalive(self, every_seconds: float = 15.0) -> None:
        """Ping until cancelled; run as a background task for long calls."""
        while True:
            await asyncio.sleep(every_seconds)
            try:
                await self.send_control({"type": "ping"})
            except Exception:  # noqa: BLE001 - the socket is gone; stop quietly
                return

    async def events(self) -> AsyncIterator[tuple[str, Any]]:
        """Yield ("audio", bytes) and ("control", dict) until the call ends."""
        async for message in self.ws:
            if isinstance(message, bytes):
                yield "audio", message
                continue
            try:
                yield "control", json.loads(message)
            except json.JSONDecodeError:
                continue

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self.hangup()
            except Exception:  # noqa: BLE001 - closing anyway
                pass
            try:
                await self._ws.close()
            finally:
                self._ws = None


async def place_call(
    origin: str,
    on_control: Callable[[dict[str, Any]], Any] | None = None,
    agent_key: str | None = None,
    api_base: str | None = None,
) -> ZoipCall:
    """Mint a token and open the socket in one step."""
    key = agent_key or os.getenv("ZOIP_AGENT_KEY", "")
    if not key:
        raise ZoipError("ZOIP_AGENT_KEY is not set")
    session = await mint_session(
        key, origin, api_base or os.getenv("ZOIP_API_BASE", "https://api.zoipai.com")
    )
    call = ZoipCall(session, origin)
    await call.__aenter__()
    if on_control is not None:
        on_control({"type": "connected", "agent_name": session.agent_name})
    return call
