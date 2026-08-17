# Snapp Maps MCP for Zoip

A standalone, deployable MCP service for Persian ride booking. Zoip handles
speech recognition, the language model, speech generation, and turn-taking.
This service resolves spoken Iranian addresses, remembers the selected source
and destination, builds the road route, and streams the same map state to the
passenger UI.

The directory is a complete repository: it can be pushed by itself, installed
as the `v6` Python package from any clone-directory name, or deployed with the
included Dockerfile.

## Architecture

```text
Passenger browser ──Opus──► this service ──Origin-bound WS──► Zoip
Passenger browser ◄─map WS── this service ◄──MCP tools────── Zoip agent
                                          ├── Parsimap
                                          ├── Neshan
                                          └── Digikala fallback
```

The full application must be deployed as one service when the live map is
needed. MCP tool calls and `/api/map/{session_id}` currently share an in-memory
session bus. Hosting only `mcp_server.py` somewhere else would let Zoip hear
tool results but would not update a separately running browser map.

## What is included

```text
.
├── app.py                 FastAPI host, health checks, UI, audio relay, map WS
├── mcp_server.py          search_address, select_candidate, complete_ride
├── geocoding.py           Persian normalization and three-provider geocoding
├── session_bus.py         per-call candidates, selected points, map events
├── zoip_client.py         Zoip session minting and Opus/control transport
├── register_with_zoip.py  optional API-based MCP registration helper
├── static/                standalone RTL call and Neshan map UI
├── tests/                 offline contract tests
├── pyproject.toml         installable Python package definition
├── Dockerfile             production container, non-root, one worker
├── .env.example           environment-variable template without secrets
└── .gitignore             prevents credentials and local artifacts from push
```

No file imports anything from v5 at runtime.

## MCP contract

Public MCP endpoint:

```text
https://<deployment-domain>/mcp
```

Zoip configuration:

| Setting | Value |
|---|---|
| Transport | `streamable_http` |
| Server URL | `https://<deployment-domain>/mcp` |
| Authentication | `bearer` |
| Bearer value | Same secret as `MCP_AUTH_TOKEN` |

Expected tools:

| Tool | Purpose |
|---|---|
| `search_address` | Return at most three speakable address candidates |
| `select_candidate` | Lock the passenger's selected source or destination |
| `complete_ride` | Publish the accepted or rejected terminal result |

The agent must copy the call correlation value supplied in its caller context
into `session_id` on every tool invocation. The MCP server instructions tell
the agent to do this automatically.

## Environment variables

Copy `.env.example` to `.env.local` for local development. In production, set
these in the hosting platform rather than uploading an environment file.

### Required for MCP address and route tools

| Variable | Description |
|---|---|
| `MCP_AUTH_TOKEN` | Strong random bearer secret shared only with Zoip |
| `PARSIMAP_API_KEY` | Primary forward-geocoding provider key |
| `NESHAN_API_KEY` | Server-side Search/Directions service key |
| `PRIMARY_GEOCODER` | Usually `parsimap` |

Digikala is a keyless fallback. `DIGIKALA_COOKIE` is optional and must never be
committed.

### Required for the hosted passenger UI and Zoip audio relay

| Variable | Description |
|---|---|
| `ZOIP_AGENT_KEY` | Web-channel agent key used only by the server |
| `ZOIP_API_BASE` | Normally `https://api.zoipai.com` |
| `ZOIP_ORIGIN` | Origin allowed for this agent in Zoip; used upstream by the relay |
| `NESHAN_MAP_KEY` | Public `web.*` key for the browser map |

The short-lived Zoip call token stays server-side. The passenger may open the
deployed UI from a different public origin because audio passes through the
same-origin `/api/call/{session_id}` relay.

### Only required by the registration helper

| Variable | Description |
|---|---|
| `ZOIP_EMAIL` | Zoip panel login email |
| `ZOIP_PASSWORD` | Zoip panel login password |
| `ZOIP_AGENT_ID` | Agent that should receive this MCP server |

Do not give repository collaborators `.env.local`, Zoip passwords, agent keys,
provider keys, cookies, or the production bearer token.

## Local development

Python 3.11 or newer is required.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[test]'
cp .env.example .env.local
# Fill .env.local without committing it.
uvicorn v6.app:app --host 0.0.0.0 --port 8000 --workers 1
```

Open `http://localhost:8000/`.

Useful endpoints:

| Endpoint | Purpose |
|---|---|
| `GET /health` | Side-effect-free deployment health probe |
| `GET /api/health` | Same probe under the API namespace |
| `GET /` | Passenger call and live-map UI |
| `POST /api/call/session` | Mint a server-held Zoip call session |
| `WS /api/call/{session_id}` | Same-origin Opus/control relay |
| `WS /api/map/{session_id}` | Candidate, selected-point, route, result events |
| `POST /mcp` | Zoip Streamable HTTP MCP requests |

Visual previews do not create metered calls:

```text
http://localhost:8000/?preview=candidates
http://localhost:8000/?preview=final
```

Run the offline tests:

```bash
pytest
```

## Docker deployment

Build and run locally:

```bash
docker build -t snapp-maps-mcp .
docker run --rm --env-file .env.local -p 8000:8000 snapp-maps-mcp
```

The image:

- installs the repository as the `v6` Python package;
- runs as an unprivileged user;
- honors the hosting platform's `PORT` variable;
- runs exactly one worker;
- exposes a Docker health check against `/health`.

The Dockerfile works on services that build a repository-provided container,
including Cloud Run, Fly.io, Railway, Render, and similar platforms. Configure
HTTPS at the platform/load-balancer layer.

## Register with Zoip

The deployment must already be reachable over public HTTPS. Verify first:

```bash
curl -fsS https://<deployment-domain>/health
```

Expected response:

```json
{"status":"ok","service":"snapp-maps-mcp","version":"0.2.0"}
```

Register through the Zoip panel using the MCP contract above, or use the
included helper after setting `ZOIP_EMAIL`, `ZOIP_PASSWORD`, `ZOIP_AGENT_ID`,
and `MCP_AUTH_TOKEN`:

```bash
python -m v6.register_with_zoip \
  --server-url https://<deployment-domain>/mcp
```

The helper creates the Streamable HTTP MCP record, checks reachability, and
attaches it to the configured agent. Do not run it repeatedly without checking
the panel; each successful run creates another server record.

## Push and handoff checklist

1. Treat this directory as the repository root.
2. Confirm `git status --ignored` shows `.env.local` and `.venv/` as ignored.
3. Push code, `.env.example`, Dockerfile, tests, and this README only.
4. Give the Zoip deployment team provider credentials through their secret
   manager, never through Git.
5. Deploy one container/worker and verify `/health` over HTTPS.
6. Register `https://<domain>/mcp` as Streamable HTTP with bearer auth.
7. Attach the MCP server to the correct Zoip agent.
8. Open the deployed `/` UI for calls that must show the live selected points.
9. Confirm the server access log receives `/mcp` requests after a spoken
   address. If audio works but no `/mcp` request appears, the agent is not
   attached to this deployment.

## Production constraints

- Session state is in process. Run one worker. For horizontal scaling, replace
  `session_bus` and pending call storage with Redis and add expiry.
- Restrict the public `NESHAN_MAP_KEY` to the deployment domain.
- Place rate limiting or authenticated access in front of
  `/api/call/session`; it can create metered Zoip calls.
- Keep `MCP_AUTH_TOKEN` enabled in production. When it is empty, `/mcp` is
  intentionally unauthenticated for local development.
- Use a stable HTTPS domain. An ephemeral tunnel URL must be re-registered in
  Zoip whenever it changes.

## License and ownership

No license is declared in this repository. Confirm internal ownership and
distribution terms before making the repository public.
