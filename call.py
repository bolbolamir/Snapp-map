"""Drive a real Zoip call from the terminal — no browser, no widget.

    python -m v6.call                      # listen to the agent's greeting
    python -m v6.call --seconds 60         # stay on the line longer
    python -m v6.call --save greeting.opus # keep the agent's audio

Audio is captured as raw Opus packets exactly as ZRelay sends them. Decoding
them to speakers needs an Opus decoder (the browser gets one free via
WebCodecs); this tool proves the transport and prints the live transcript,
which is what the v6 integration actually depends on.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
load_dotenv(ROOT / ".env.local", override=True)

from v6.zoip_client import ZoipError, mint_session, ZoipCall  # noqa: E402


async def run(seconds: float, origin: str, save: str | None) -> int:
    key = os.getenv("ZOIP_AGENT_KEY", "")
    if not key:
        print("set ZOIP_AGENT_KEY in .env.local")
        return 2

    session = await mint_session(
        key, origin, os.getenv("ZOIP_API_BASE", "https://api.zoipai.com")
    )
    print(f"agent   : {session.agent_name}")
    print(f"ws      : {session.ws_url}")

    audio = bytearray()
    packets = 0
    # Partial transcript text, kept per role: the agent and the caller are
    # transcribed concurrently and each closes with its own final frame.
    said: dict[str, list[str]] = {}

    async with ZoipCall(session, origin) as call:
        print("connected — listening\n")
        pinger = asyncio.create_task(call.keepalive())
        try:
            async with asyncio.timeout(seconds):
                async for kind, payload in call.events():
                    if kind == "audio":
                        packets += 1
                        audio.extend(payload)
                        continue
                    if payload.get("type") == "transcript":
                        role = payload.get("role", "ai")
                        text = payload.get("text", "")
                        if payload.get("final"):
                            # Finals arrive per role and carry no text — the
                            # partials already did. Close only that speaker's
                            # line, or the agent's words get filed under the
                            # caller's final, which lands first.
                            line = "".join(said.pop(role, [])).strip()
                            if line:
                                who = "agent" if role == "ai" else "caller"
                                print(f"\n[{who}] {line}\n")
                        elif text:
                            said.setdefault(role, []).append(text)
                            print(text, end="", flush=True)
                    elif payload.get("type") == "tool":
                        print(f"\n[tool] {payload.get('name')} {payload.get('status')}")
                    elif payload.get("type") == "interrupt":
                        print("\n[interrupt]")
        except TimeoutError:
            pass
        finally:
            pinger.cancel()

    print(f"\n\nopus packets: {packets}  ({len(audio)} bytes)")
    if save and audio:
        Path(save).write_bytes(bytes(audio))
        print(f"saved raw opus to {save}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=30.0)
    parser.add_argument(
        "--origin",
        default=os.getenv("ZOIP_ORIGIN", "http://localhost:8000"),
        help="Must be allow-listed for this agent in the Zoip panel",
    )
    parser.add_argument("--save", default=None, help="Write received Opus packets here")
    args = parser.parse_args()
    try:
        return asyncio.run(run(args.seconds, args.origin, args.save))
    except ZoipError as exc:
        print(f"call failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
