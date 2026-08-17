"""v6 host: the map UI, the browser event socket, and the MCP server in one app.

Everything the passenger hears is Zoip's. Everything the passenger sees on the
map is ours, and arrives here:

    GET  /                  the page that loads Zoip's widget and the map
    WS   /api/map/{sid}     map events for one call (pins, route)
    *    /mcp               MCP endpoint Zoip calls our tools on

Run:  uvicorn v6.app:app --port 8000
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
load_dotenv(ROOT / ".env.local", override=True)

from v6.mcp_server import mcp  # noqa: E402
from v6.session_bus import bus  # noqa: E402
from v6.zoip_client import ZoipCall, ZoipError, ZoipSession, mint_session  # noqa: E402

HERE = Path(__file__).resolve().parent

# The MCP server owns a background task group for streamable_http, so the app
# must run inside its session manager or every tool call fails at connect time.
mcp_app = mcp.streamable_http_app(stateless_http=True, json_response=True)

app = FastAPI(title="Snapp v6 (Zoip voice + Persian maps)", lifespan=mcp_app.router.lifespan_context)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


def _valid_mcp_authorization(value: str) -> bool:
    expected = os.getenv("MCP_AUTH_TOKEN", "").strip()
    if not expected:
        return True
    scheme, _, credential = value.partition(" ")
    return scheme.lower() == "bearer" and secrets.compare_digest(credential, expected)


@app.middleware("http")
async def protect_mcp(request: Request, call_next):
    """Enforce the bearer value configured in Zoip for the public MCP route."""
    if request.url.path.startswith("/mcp") and not _valid_mcp_authorization(
        request.headers.get("Authorization", "")
    ):
        return JSONResponse(
            {"detail": "invalid MCP bearer token"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    return await call_next(request)


class CallSessionRequest(BaseModel):
    client_session_id: str = Field(default="", alias="clientSessionId", max_length=128)

    model_config = {"populate_by_name": True}


@dataclass
class _PendingCall:
    session: ZoipSession
    origin: str
    created_at: float


# A minted Zoip token lives for only 60 seconds. It stays server-side until
# the browser opens our same-origin audio relay, then is consumed exactly once.
_pending_calls: dict[str, _PendingCall] = {}
_PENDING_CALL_TTL_SECONDS = 55.0


def _store_pending_call(session_id: str, session: ZoipSession, origin: str) -> None:
    now = time.monotonic()
    expired = [
        key
        for key, pending in _pending_calls.items()
        if now - pending.created_at > _PENDING_CALL_TTL_SECONDS
    ]
    for key in expired:
        _pending_calls.pop(key, None)
    _pending_calls[session_id] = _PendingCall(session, origin, now)


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(HERE / "static" / "index.html")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    return Response(status_code=204)


@app.get("/health", include_in_schema=False)
@app.get("/api/health")
async def health() -> dict[str, str]:
    """Deployment probe that never calls Zoip or a geocoding provider."""
    return {"status": "ok", "service": "snapp-maps-mcp", "version": "0.2.0"}


@app.get("/api/config")
async def config() -> dict[str, str | bool]:
    """Browser-visible settings.

    The Zoip agent key is deliberately absent: v6 mints sessions server-side
    (see `/api/call/session`) so the browser never holds a callable credential
    and the origin check is enforced against *our* host, not the visitor's.
    """
    return {
        # A Neshan *web* key is meant to be public; the service.* key is not.
        "neshanMapKey": os.getenv("NESHAN_MAP_KEY", ""),
        "mapConfigured": os.getenv("NESHAN_MAP_KEY", "").startswith("web."),
    }


@app.post("/api/call/session")
async def call_session(request: CallSessionRequest | None = None) -> dict[str, str]:
    """Mint a Zoip call and return only our same-origin relay URL.

    Both the agent key and short-lived Zoip token stay on the server. This also
    removes Zoip's exact-Origin constraint from the passenger's browser: the
    server opens the upstream socket with the configured allowed origin.
    """
    origin = os.getenv("ZOIP_ORIGIN", "http://localhost:8000")
    client_session_id = (request.client_session_id if request else "").strip() or str(uuid4())
    try:
        session = await mint_session(
            os.getenv("ZOIP_AGENT_KEY", ""),
            origin,
            os.getenv("ZOIP_API_BASE", "https://api.zoipai.com"),
            # Zoip gives this to the agent as caller context. MCP instructions
            # tell it to copy the value after `map:` into every map tool call.
            caller_name=f"map:{client_session_id}",
        )
    except ZoipError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    session_id = session.session_id or client_session_id
    bus.register(session_id, aliases=[client_session_id, f"map:{client_session_id}"])
    _store_pending_call(session_id, session, origin)
    return {
        "wsUrl": f"/api/call/{session_id}",
        "agentName": session.agent_name,
        "sessionId": session_id,
    }


@app.websocket("/api/call/{session_id}")
async def call_socket(websocket: WebSocket, session_id: str) -> None:
    """Relay Opus and control frames between the browser and Zoip.

    The browser now talks only to v6's own origin. The upstream Zoip socket is
    opened here with the origin that was used to mint the token, so running v6
    on port 8765 (or behind a proxy) no longer causes an Origin mismatch.
    """
    await websocket.accept()
    pending = _pending_calls.pop(session_id, None)
    if pending is None or time.monotonic() - pending.created_at > _PENDING_CALL_TTL_SECONDS:
        await websocket.send_json(
            {"type": "error", "message": "نشست تماس منقضی شده؛ دوباره تماس را شروع کنید."}
        )
        await websocket.close(code=4404)
        return

    try:
        async with ZoipCall(pending.session, pending.origin) as call:
            async def browser_to_zoip() -> None:
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    if message.get("bytes") is not None:
                        await call.ws.send(message["bytes"])
                    elif message.get("text") is not None:
                        # Preserve Zoip's JSON control frame exactly. Parsing is
                        # only a guard against accidentally proxying arbitrary text.
                        json.loads(message["text"])
                        await call.ws.send(message["text"])

            async def zoip_to_browser() -> None:
                async for kind, payload in call.events():
                    if kind == "audio":
                        await websocket.send_bytes(payload)
                    else:
                        await websocket.send_json(payload)

            tasks = {
                asyncio.create_task(browser_to_zoip()),
                asyncio.create_task(zoip_to_browser()),
            }
            done, remaining = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in remaining:
                task.cancel()
            await asyncio.gather(*remaining, return_exceptions=True)
            for task in done:
                exception = task.exception()
                if exception is not None:
                    raise exception
    except WebSocketDisconnect:
        pass
    except (ZoipError, json.JSONDecodeError) as exc:
        try:
            await websocket.send_json({"type": "error", "message": str(exc)})
            await websocket.close(code=1011)
        except (RuntimeError, WebSocketDisconnect):
            pass
    finally:
        try:
            await websocket.close()
        except (RuntimeError, WebSocketDisconnect):
            pass


@app.websocket("/api/map/{session_id}")
async def map_socket(websocket: WebSocket, session_id: str) -> None:
    """Stream pins and routes for one call to the browser."""
    await websocket.accept()
    try:
        async for event in bus.subscribe(session_id):
            await websocket.send_json(event)
    except WebSocketDisconnect:
        pass
    finally:
        bus.drop(session_id)


# Mounted last so it does not shadow the routes above.
app.mount("/", mcp_app)
