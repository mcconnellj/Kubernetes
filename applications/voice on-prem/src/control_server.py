#!/usr/bin/env python3
"""Mobile control server for the Mac 1 voice agent.

Serves the single-button listening page, reports/toggles the same launchd
voice-agent state used by the Menu Bar script (voice-agent-control.sh), and
proxies the audio endpoints (WebRTC offer + WebSocket PCM) to the voice agent
web server on 127.0.0.1:8765.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import ssl
import sys
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

VOICE_DIR = Path(
    os.environ.get("VOICE_DIR", str(Path.home() / ".local/share/global-cloudwork-voice"))
)
CTL = VOICE_DIR / "voice-agent-control.sh"
HERE = Path(__file__).resolve().parent
AUDIO_HTTP = os.environ.get("VOICE_AUDIO_HTTP", "http://127.0.0.1:8765")
AUDIO_WS = os.environ.get("VOICE_AUDIO_WS", "ws://127.0.0.1:8765/ws")
OPENCODE_URL = os.environ.get("VOICE_OPENCODE_URL", "http://127.0.0.1:49374").rstrip("/")
OPENCODE_DIR = os.environ.get("VOICE_OPENCODE_DIRECTORY", str(Path.home()))
OPENCODE_MODEL = os.environ.get("VOICE_OPENCODE_MODEL", "")
SESSION_FILE = VOICE_DIR / "state" / "opencode-session.json"


async def _run_ctl(arg: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        str(CTL),
        arg,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(VOICE_DIR),
    )
    out, _ = await proc.communicate()
    text = out.decode("utf-8", "replace").strip()
    return (proc.returncode if proc.returncode is not None else 1), text


async def agent_status() -> dict:
    rc, raw = await _run_ctl("status")
    loaded = False
    pid = None
    ps_state = ""
    muted = "no"
    m = re.search(r"\bloaded\b", raw)
    if m:
        loaded = True
        pm = re.search(r"\bpid=([^\s]+)", raw)
        if pm and pm.group(1) != "none":
            pid = pm.group(1)
        sm = re.search(r"\bstate=([^\s]+)", raw)
        if sm:
            ps_state = sm.group(1)
        mm = re.search(r"\bmuted=(\w+)", raw)
        if mm:
            muted = mm.group(1)
    else:
        mm = re.search(r"\bmuted=(\w+)", raw)
        if mm:
            muted = mm.group(1)

    if loaded and pid:
        if ps_state.startswith("T"):
            state = "paused"
        else:
            state = "listening"
    elif loaded and not pid:
        state = "starting"
    else:
        state = "stopped"

    listening = state == "listening"
    labels = {
        "listening": "Listening",
        "paused": "Not listening (paused)",
        "stopped": "Not listening (stopped)",
        "starting": "Starting…",
    }
    return {
        "ok": True,
        "listening": listening,
        "state": state,
        "label": labels.get(state, state),
        "pid": pid,
        "process_state": ps_state,
        "muted": muted == "yes",
        "raw": raw,
        "rc": rc,
    }


async def index(_request: web.Request) -> web.StreamResponse:
    resp = web.FileResponse(HERE / "index.html")
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


async def api_status(_request: web.Request) -> web.Response:
    return web.json_response(await agent_status())


async def api_toggle(request: web.Request) -> web.Response:
    status = await agent_status()
    want = None
    try:
        if request.can_read_body:
            body = await request.json()
            if isinstance(body, dict) and "listening" in body:
                want = bool(body["listening"])
    except Exception:
        want = None

    if want is None:
        want = not status["listening"]

    if want:
        await _run_ctl("play")
    else:
        await _run_ctl("pause")
    await asyncio.sleep(0.35)
    new_status = await agent_status()
    new_status["requested"] = "listening" if want else "not listening"
    return web.json_response(new_status)


def _oc_auth_header() -> str:
    try:
        data = json.loads((Path.home() / ".config/opencode/service.json").read_text())
        password = str(data.get("password", ""))
        if password:
            token = base64.b64encode(f"opencode:{password}".encode()).decode()
            return f"Basic {token}"
    except Exception:
        pass
    return ""


def _load_session_id() -> str:
    try:
        return str(json.loads(SESSION_FILE.read_text()).get("session_id", ""))
    except Exception:
        return ""


def _store_session_id(session_id: str) -> None:
    SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
    SESSION_FILE.write_text(json.dumps({"session_id": session_id}))


def _split_model(value: str):
    value = (value or "").strip()
    if "/" not in value:
        return None
    provider, model_id = value.split("/", 1)
    return (provider, model_id) if provider and model_id else None


def _summarize_messages(messages) -> str:
    lines = []
    for message in messages:
        role = message.get("type", "?")
        texts = [
            str(part.get("text", "")).strip()
            for part in message.get("content", [])
            if part.get("type") == "text"
        ]
        text = " ".join(t for t in texts if t)
        if text:
            lines.append(f"{role}: {text}")
    return "\n".join(lines)[-6000:]


async def api_refresh(_request: web.Request) -> web.Response:
    """Summarize the current session, start a fresh one seeded with that summary
    and the old session id, then restart the agent onto it."""
    headers = {}
    auth = _oc_auth_header()
    if auth:
        headers["Authorization"] = auth

    old_id = _load_session_id()
    messages = []
    if old_id:
        try:
            async with ClientSession(timeout=ClientTimeout(total=15)) as session:
                async with session.get(
                    f"{OPENCODE_URL}/api/session/{old_id}/message?order=desc&limit=200",
                    headers=headers,
                ) as resp:
                    data = await resp.json()
                    messages = list(reversed((data or {}).get("data", [])))
        except Exception:
            messages = []
    summary = _summarize_messages(messages)

    payload = {"title": "Voice Agent (refreshed)"}
    if OPENCODE_DIR:
        payload["location"] = {"directory": OPENCODE_DIR}
    model = _split_model(OPENCODE_MODEL)
    if model:
        payload["model"] = {"providerID": model[0], "id": model[1]}

    try:
        async with ClientSession(timeout=ClientTimeout(total=20)) as session:
            async with session.post(
                f"{OPENCODE_URL}/api/session", json=payload, headers=headers
            ) as resp:
                data = await resp.json()
        new_id = data["data"]["id"]
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": f"create session failed: {exc}"}, status=502
        )

    _store_session_id(new_id)

    seed = (
        "Context refresh. This session replaces a prior voice session.\n"
        f"Previous session id: {old_id or 'none'}.\n"
        "If you need more detail than the summary below, read the prior conversation with "
        f"GET /api/session/{old_id}/message?order=desc&limit=200.\n\n"
        "Summary of the prior conversation (oldest to newest):\n"
        f"{summary}"
    )
    try:
        async with ClientSession(timeout=ClientTimeout(total=20)) as session:
            await session.post(
                f"{OPENCODE_URL}/api/session/{new_id}/prompt",
                json={"text": seed},
                headers=headers,
            )
    except Exception:
        pass

    restarted = False
    try:
        rc, _ = await _run_ctl("refresh")
        restarted = rc == 0
    except Exception:
        restarted = False

    return web.json_response(
        {
            "ok": True,
            "old": old_id,
            "new": new_id,
            "messages": len(messages),
            "restarted": restarted,
        }
    )


async def proxy_http(request: web.Request) -> web.Response:
    url = AUDIO_HTTP + "/api/offer"
    body = await request.read()
    headers = {}
    if request.headers.get("Content-Type"):
        headers["Content-Type"] = request.headers["Content-Type"]
    timeout = ClientTimeout(total=20)
    try:
        async with ClientSession(timeout=timeout) as session:
            async with session.request(
                request.method, url, data=body, headers=headers
            ) as resp:
                data = await resp.read()
                return web.Response(
                    body=data,
                    status=resp.status,
                    content_type=resp.headers.get("Content-Type", "application/json"),
                )
    except Exception as exc:
        return web.json_response(
            {"error": f"voice agent audio server unavailable: {exc}"}, status=503
        )


async def proxy_ws(request: web.Request) -> web.StreamResponse:
    ws_server = web.WebSocketResponse(heartbeat=20, max_msg_size=0)
    await ws_server.prepare(request)
    client_session = ClientSession()
    ws_client = None
    # Preserve the client's query string (e.g. ?client_id=...) so the audio
    # server can resume the same warm session across reconnects.
    ws_url = AUDIO_WS
    if request.query_string:
        ws_url = f"{AUDIO_WS}?{request.query_string}"
    try:
        ws_client = await client_session.ws_connect(
            ws_url, heartbeat=20, max_msg_size=0
        )
    except Exception as exc:
        await ws_server.close(code=1013, message=f"audio unavailable: {exc}".encode()[:120])
        await client_session.close()
        return ws_server

    async def client_to_agent():
        try:
            async for msg in ws_server:
                if msg.type == WSMsgType.BINARY:
                    await ws_client.send_bytes(msg.data)
                elif msg.type == WSMsgType.TEXT:
                    await ws_client.send_str(msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                    break
        except Exception:
            pass
        finally:
            try:
                await ws_client.close()
            except Exception:
                pass

    async def agent_to_client():
        try:
            async for msg in ws_client:
                if msg.type == WSMsgType.BINARY:
                    await ws_server.send_bytes(msg.data)
                elif msg.type == WSMsgType.TEXT:
                    await ws_server.send_str(msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                    break
        except Exception:
            pass
        finally:
            try:
                await ws_server.close()
            except Exception:
                pass

    t1 = asyncio.create_task(client_to_agent())
    t2 = asyncio.create_task(agent_to_client())
    try:
        done, pending = await asyncio.wait(
            {t1, t2}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        for task in pending:
            try:
                await task
            except Exception:
                pass
    finally:
        try:
            await ws_client.close()
        except Exception:
            pass
        await client_session.close()
        try:
            await ws_server.close()
        except Exception:
            pass
    return ws_server


async def _audio_health() -> dict | None:
    try:
        async with ClientSession(timeout=ClientTimeout(total=1.5)) as session:
            async with session.get(AUDIO_HTTP + "/healthz") as resp:
                if resp.status == 200:
                    return await resp.json()
    except Exception:
        return None
    return None


async def healthz(_request: web.Request) -> web.Response:
    status = await agent_status()
    audio = await _audio_health()
    return web.json_response(
        {
            "ok": True,
            "agent": status,
            "audio_server_reachable": audio is not None,
            "audio": audio,
        }
    )


async def api_audio(_request: web.Request) -> web.Response:
    """Passthrough of the audio server's /healthz (warm-session view)."""
    audio = await _audio_health()
    if audio is None:
        return web.json_response(
            {"ok": False, "error": "voice agent audio server unavailable"}, status=503
        )
    return web.json_response(audio)


async def _hid_idle_seconds() -> float | None:
    try:
        proc = await asyncio.create_subprocess_exec(
            "/usr/sbin/ioreg",
            "-c",
            "IOHIDSystem",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
    except Exception:
        return None
    match = re.search(rb'"HIDIdleTime"\s*=\s*(\d+)', out)
    if not match:
        return None
    return int(match.group(1)) / 1_000_000_000


async def _display_idle_watcher() -> None:
    """Emulate an idle display timeout, only when explicitly enabled.

    pmset already has system sleep disabled, but its displaysleep is 0 (never).
    pmset requires root to change that timeout, while displaysleepnow works for
    the logged-in user, so this could emulate an idle display timeout.

    Disabled by default (threshold <= 0): on this Mac the LG UltraGear display
    does not reliably wake from a pmset display sleep over HDMI and comes back
    as "no signal". Set VOICE_DISPLAY_SLEEP_SECS to a positive number of
    seconds to re-enable the old behaviour.
    """
    threshold = float(os.environ.get("VOICE_DISPLAY_SLEEP_SECS", "0"))
    if threshold <= 0:
        return
    slept = False
    while True:
        await asyncio.sleep(15)
        idle = await _hid_idle_seconds()
        if idle is None:
            continue
        if idle < threshold:
            slept = False
            continue
        if slept:
            continue
        try:
            proc = await asyncio.create_subprocess_exec(
                "/usr/bin/pmset",
                "displaysleepnow",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
        except Exception:
            pass
        slept = True


async def _start_display_watcher(app: web.Application) -> None:
    app["display_watcher"] = asyncio.create_task(_display_idle_watcher())


async def _stop_display_watcher(app: web.Application) -> None:
    task = app.get("display_watcher")
    if task:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


def create_app() -> web.Application:
    app = web.Application(client_max_size=16 * 1024 * 1024)
    app.on_startup.append(_start_display_watcher)
    app.on_cleanup.append(_stop_display_watcher)
    app.router.add_get("/", index)
    app.router.add_get("/index.html", index)
    app.router.add_get("/api/status", api_status)
    app.router.add_post("/api/toggle", api_toggle)
    app.router.add_post("/api/refresh", api_refresh)
    app.router.add_get("/api/agent", api_status)
    app.router.add_get("/api/audio", api_audio)
    app.router.add_route("*", "/api/offer", proxy_http)
    app.router.add_get("/ws", proxy_ws)
    app.router.add_get("/healthz", healthz)
    return app


def _load_ssl_context() -> ssl.SSLContext | None:
    """mkcert cert for this host, or None when the files are absent."""
    cert = HERE / "voice.pem"
    key = HERE / "voice-key.pem"
    if cert.exists() and key.exists():
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        return ctx
    return None


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


def _make_mux(http_port: int, https_port: int):
    """Byte-sniffing front door: TLS handshakes (0x16) go to the TLS backend,
    everything else (an HTTP method) to the plain backend.

    This lets one port serve both the phone, which reaches this Mac as plain
    HTTP through the OpenWRT router, and the Android WebView / desktop browser,
    which load https://<host>:8787/ for a secure origin (getUserMedia). Neither
    side is broken by the other.
    """

    async def _mux(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            first = await asyncio.wait_for(reader.readexactly(1), timeout=30)
        except Exception:
            writer.close()
            return
        backend = https_port if first == b"\x16" else http_port
        try:
            b_reader, b_writer = await asyncio.open_connection("127.0.0.1", backend)
        except Exception:
            writer.close()
            return
        b_writer.write(first)
        await b_writer.drain()
        await asyncio.gather(_pump(reader, b_writer), _pump(b_reader, writer))

    return _mux


async def _serve_dual(host: str, port: int, ssl_context: ssl.SSLContext) -> None:
    """One aiohttp app behind two loopback listeners, fronted by the mux."""
    http_port = int(os.environ.get("VOICE_CONTROL_HTTP_BACKEND_PORT", "8790"))
    https_port = int(os.environ.get("VOICE_CONTROL_HTTPS_BACKEND_PORT", "8791"))
    runner = web.AppRunner(create_app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", http_port).start()
    await web.TCPSite(runner, "127.0.0.1", https_port, ssl_context=ssl_context).start()
    mux = await asyncio.start_server(_make_mux(http_port, https_port), host, port)
    async with mux:
        await mux.serve_forever()


def main() -> None:
    port = int(os.environ.get("VOICE_CONTROL_PORT", "8787"))
    host = os.environ.get("VOICE_CONTROL_HOST", "0.0.0.0")
    ssl_context = _load_ssl_context()
    # VOICE_CONTROL_TLS: "" (default) = dual (HTTP + HTTPS on one port, when a
    # cert exists; HTTP-only without one), "0" = HTTP-only, "1" = TLS-only.
    # Dual is the default so the phone (plain HTTP via the OpenWRT router) and
    # the Android WebView / browser (https://<host>:8787/) both work.
    setting = os.environ.get("VOICE_CONTROL_TLS", "").strip().lower()
    if setting in ("0", "false", "no", "off"):
        mode = "http"
    elif setting in ("1", "true", "yes", "on"):
        mode = "tls"
    else:
        mode = "dual" if ssl_context is not None else "http"
    if mode == "dual":
        asyncio.run(_serve_dual(host, port, ssl_context))
        return
    web.run_app(
        create_app(),
        host=host,
        port=port,
        access_log=None,
        print=None,
        ssl_context=ssl_context if mode == "tls" else None,
    )


if __name__ == "__main__":
    main()
