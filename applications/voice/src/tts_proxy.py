#!/usr/bin/env python3
"""Local TCP forwarding proxy for the Mac 2 Ollama TTS endpoint.

The voice agent runs as a user LaunchAgent, which macOS Local Network privacy
can block from reaching other LAN hosts even when the same binary from an
interactive shell can. Binding this proxy to localhost lets the agent reach
Mac 2's Ollama service at 127.0.0.1:11435 without using a LAN address.
"""

from __future__ import annotations

import asyncio
import os
import signal

LISTEN_HOST = os.environ.get("TTS_PROXY_LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("TTS_PROXY_LISTEN_PORT", "11435"))
TARGET_HOST = os.environ.get("TTS_PROXY_TARGET_HOST", "192.168.2.17")
TARGET_PORT = int(os.environ.get("TTS_PROXY_TARGET_PORT", "11434"))


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def _handle(
    client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
) -> None:
    try:
        target_reader, target_writer = await asyncio.open_connection(TARGET_HOST, TARGET_PORT)
    except Exception:
        try:
            client_writer.close()
            await client_writer.wait_closed()
        except Exception:
            pass
        return
    await asyncio.gather(
        _pipe(client_reader, target_writer),
        _pipe(target_reader, client_writer),
        return_exceptions=True,
    )


async def _main() -> None:
    server = await asyncio.start_server(_handle, LISTEN_HOST, LISTEN_PORT)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    async with server:
        await stop.wait()


if __name__ == "__main__":
    asyncio.run(_main())
