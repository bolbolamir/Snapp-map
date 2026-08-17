from __future__ import annotations

import asyncio

from v6 import app as app_module
from v6.session_bus import SessionBus
from v6.zoip_client import ZoipSession


def test_health_is_side_effect_free():
    assert asyncio.run(app_module.health()) == {
        "status": "ok",
        "service": "snapp-maps-mcp",
        "version": "0.2.0",
    }


def test_call_session_returns_real_zoip_id_and_registers_browser_alias(monkeypatch):
    seen: dict = {}

    async def fake_mint(agent_key, origin, api_base, caller_name="", caller_email=""):
        seen.update({
            "agent_key": agent_key,
            "origin": origin,
            "caller_name": caller_name,
        })
        return ZoipSession(
            token="short-token",
            ws_url="wss://zoip.example/ws",
            agent_name="Snapp",
            session_id="zoip-jti",
        )

    fresh_bus = SessionBus()
    monkeypatch.setattr(app_module, "mint_session", fake_mint)
    monkeypatch.setattr(app_module, "bus", fresh_bus)
    monkeypatch.setattr(app_module, "_pending_calls", {})

    payload = asyncio.run(app_module.call_session(
        app_module.CallSessionRequest(clientSessionId="browser-id")
    ))

    assert payload["sessionId"] == "zoip-jti"
    assert payload["wsUrl"] == "/api/call/zoip-jti"
    assert "token" not in payload
    assert seen["caller_name"] == "map:browser-id"
    assert fresh_bus.resolve("browser-id") == "zoip-jti"
    assert fresh_bus.resolve("map:browser-id") == "zoip-jti"
    assert app_module._pending_calls["zoip-jti"].session.token == "short-token"


def test_call_session_falls_back_to_browser_id_for_an_opaque_token(monkeypatch):
    async def fake_mint(*args, **kwargs):
        return ZoipSession(token="opaque", ws_url="wss://zoip.example/ws")

    monkeypatch.setattr(app_module, "mint_session", fake_mint)
    monkeypatch.setattr(app_module, "bus", SessionBus())
    monkeypatch.setattr(app_module, "_pending_calls", {})

    payload = asyncio.run(app_module.call_session(
        app_module.CallSessionRequest(clientSessionId="browser-fallback")
    ))

    assert payload["sessionId"] == "browser-fallback"


def test_mcp_bearer_auth_is_enforced_only_when_configured(monkeypatch):
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    assert app_module._valid_mcp_authorization("") is True

    monkeypatch.setenv("MCP_AUTH_TOKEN", "server-secret")
    assert app_module._valid_mcp_authorization("Bearer server-secret") is True
    assert app_module._valid_mcp_authorization("Bearer wrong") is False
    assert app_module._valid_mcp_authorization("Basic server-secret") is False
