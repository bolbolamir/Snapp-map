"""The direct Zoip client: session minting and frame demultiplexing.

These pin the two contract details that cost real debugging time — `Origin` on
the WebSocket upgrade, and binary-vs-text frame routing — without touching the
live service, which is metered and concurrency-limited.
"""

from __future__ import annotations

import asyncio
import base64
import json

import pytest

from v6.zoip_client import ZoipCall, ZoipError, ZoipSession, mint_session


def _unsigned_token(payload: dict) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _FakeClient:
    """Stands in for httpx.AsyncClient, recording what was sent."""

    def __init__(self, response: _FakeResponse) -> None:
        self._response = response
        self.calls: list[dict] = []

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def post(self, url: str, headers: dict, json: dict) -> _FakeResponse:  # noqa: A002
        self.calls.append({"url": url, "headers": headers, "json": json})
        return self._response


SESSION_PAYLOAD = {
    "token": "jwt-token",
    "ws_url": "wss://api.zoipai.com/ws/web-channel",
    "agent_name": "Callbooking Assistant",
    "webrtc_offer_url": "https://api.zoipai.com/webrtc/offer",
    "ice_servers": [{"urls": ["stun:stun.l.google.com:19302"]}],
}


def test_mint_session_sends_origin_and_agent_key(monkeypatch):
    fake = _FakeClient(_FakeResponse(200, SESSION_PAYLOAD))
    monkeypatch.setattr("v6.zoip_client.httpx.AsyncClient", lambda **_: fake)

    session = asyncio.run(mint_session("pk_live_x", "http://localhost:8000"))

    assert session.token == "jwt-token"
    assert session.agent_name == "Callbooking Assistant"
    sent = fake.calls[0]
    assert sent["url"].endswith("/public/v1/web-channel/session")
    # The origin is what the agent's allow-list is checked against.
    assert sent["headers"]["Origin"] == "http://localhost:8000"
    assert sent["json"]["agent_key"] == "pk_live_x"


def test_session_uses_zoip_jti_as_the_map_correlation_id():
    session = ZoipSession.parse({
        **SESSION_PAYLOAD,
        "token": _unsigned_token({"jti": "real-zoip-call-id", "origin": "http://localhost:8000"}),
    })

    assert session.session_id == "real-zoip-call-id"


def test_non_jwt_session_token_keeps_correlation_optional():
    session = ZoipSession.parse({**SESSION_PAYLOAD, "token": "opaque-token"})
    assert session.session_id == ""


def test_blocked_origin_names_the_error_code(monkeypatch):
    fake = _FakeClient(
        _FakeResponse(403, {"detail": "Origin not allowed", "error_code": "WEB_ORIGIN_BLOCKED"})
    )
    monkeypatch.setattr("v6.zoip_client.httpx.AsyncClient", lambda **_: fake)

    with pytest.raises(ZoipError) as excinfo:
        asyncio.run(mint_session("pk_live_x", "http://evil.example"))

    # The panel fix is only obvious if the code survives into the message.
    assert "WEB_ORIGIN_BLOCKED" in str(excinfo.value)


class _FakeWebSocket:
    def __init__(self, incoming: list) -> None:
        self._incoming = incoming
        self.sent: list = []
        self.closed = False

    async def send(self, message) -> None:
        self.sent.append(message)

    async def close(self) -> None:
        self.closed = True

    def __aiter__(self):
        async def gen():
            for item in self._incoming:
                yield item

        return gen()


def _connected_call(incoming: list) -> tuple[ZoipCall, _FakeWebSocket]:
    call = ZoipCall(ZoipSession(**{k: SESSION_PAYLOAD[k] for k in ("token", "ws_url")}), "http://localhost:8000")
    ws = _FakeWebSocket(incoming)
    call._ws = ws  # noqa: SLF001 - constructing a connected call without a network
    return call, ws


def test_connect_sends_origin_header(monkeypatch):
    seen: dict = {}

    async def fake_connect(url, **kwargs):
        seen["url"] = url
        seen["origin"] = kwargs.get("origin")
        return _FakeWebSocket([])

    monkeypatch.setattr("v6.zoip_client.websockets.connect", fake_connect)

    call = ZoipCall(ZoipSession(token="tok", ws_url="wss://host/ws"), "http://localhost:8000")
    asyncio.run(call.__aenter__())

    assert seen["url"] == "wss://host/ws?token=tok"
    # Without this header ZRelay answers 403 even with a valid token.
    assert seen["origin"] == "http://localhost:8000"


def test_events_split_opus_frames_from_control_json():
    incoming = [
        json.dumps({"type": "transcript", "role": "ai", "text": "سلام", "final": False}),
        b"\x01\x02opus",
        json.dumps({"type": "tool", "name": "search_address", "status": "running"}),
        b"\x03more",
        "not json at all",
    ]
    call, _ = _connected_call(incoming)

    async def collect():
        return [item async for item in call.events()]

    events = asyncio.run(collect())

    kinds = [kind for kind, _ in events]
    assert kinds == ["control", "audio", "control", "audio"], "unparseable text is dropped"
    assert events[0][1]["text"] == "سلام"
    assert events[1][1] == b"\x01\x02opus"
    assert events[2][1]["name"] == "search_address"


def test_control_helpers_emit_the_documented_frames():
    call, ws = _connected_call([])

    async def scenario():
        await call.interrupt()
        await call.send_audio(b"opus-packet")
        await call.hangup()

    asyncio.run(scenario())

    assert json.loads(ws.sent[0]) == {"type": "interrupt"}
    assert ws.sent[1] == b"opus-packet", "audio goes out as a bare binary frame"
    assert json.loads(ws.sent[2]) == {"type": "hangup"}


def test_close_hangs_up_so_the_call_slot_is_released():
    """A dropped socket without `hangup` keeps burning the org's concurrency."""
    call, ws = _connected_call([])

    asyncio.run(call.close())

    assert json.loads(ws.sent[-1]) == {"type": "hangup"}
    assert ws.closed is True
