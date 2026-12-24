"""Network audio transports for the Mac 1 voice agent.

Provides the phone browser audio paths:
  * WebRTC (aiortc) preferred when ICE can reach Mac 1 through the tunnel.
  * WebSocket PCM16 fallback through the HTTPS reverse proxy.

Both transports feed the same Pipecat pipeline used by the local voice agent.
"""

from __future__ import annotations

import asyncio
import fractions
import os
import time
import uuid
from typing import Any

import numpy as np
from loguru import logger

try:
    import av
    from aiortc import (
        AudioStreamTrack,
        RTCConfiguration,
        RTCIceCandidate,
        RTCPeerConnection,
        RTCSessionDescription,
    )
    from aiortc.mediastreams import MediaStreamError
    from aiortc.sdp import candidate_from_sdp
except Exception as exc:  # pragma: no cover - dependency error is logged at runtime
    raise ImportError(f"WebRTC dependencies are missing: {exc}") from exc

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
import uvicorn

from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    EndFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    StartFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.workers.runner import WorkerRunner

import voice_agent as va


class QueueInputTransport(BaseInputTransport):
    """Pipecat input transport fed with raw PCM16 bytes from network sockets."""

    def __init__(self, params: TransportParams):
        super().__init__(params)
        self.byte_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._feeder_task: asyncio.Task | None = None

    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self.set_transport_ready(frame)
        if not self._feeder_task:
            self._feeder_task = self.create_task(self._feed_loop())

    async def cleanup(self):
        if self._feeder_task:
            await self.cancel_task(self._feeder_task)
            self._feeder_task = None
        await super().cleanup()

    async def feed(self, pcm: bytes) -> None:
        if pcm:
            await self.byte_queue.put(pcm)

    async def _feed_loop(self):
        step = max(2, int(self._sample_rate * 0.02)) * self._params.audio_in_channels * 2
        buf = bytearray()
        while True:
            data = await self.byte_queue.get()
            buf.extend(data)
            while len(buf) >= step:
                chunk = bytes(buf[:step])
                del buf[:step]
                frame = InputAudioRawFrame(
                    audio=chunk,
                    sample_rate=self._sample_rate,
                    num_channels=self._params.audio_in_channels,
                )
                await self.push_audio_frame(frame)


class QueueOutputTransport(BaseOutputTransport):
    """Pipecat output transport that exposes queued PCM16 bytes to a socket."""

    def __init__(self, params: TransportParams):
        super().__init__(params)
        self.byte_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.control_queue: asyncio.Queue[str] = asyncio.Queue()

    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self.set_transport_ready(frame)

    async def process_frame(self, frame, direction):
        if isinstance(frame, InterruptionFrame):
            while True:
                try:
                    self.byte_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            await self.control_queue.put("clear")
        await super().process_frame(frame, direction)

    async def write_audio_frame(self, frame: OutputAudioRawFrame) -> bool:
        if frame.audio:
            await self.byte_queue.put(bytes(frame.audio))
            return True
        return False


class QueueTransport(BaseTransport):
    def __init__(self, in_rate: int, out_rate: int, channels: int = 1):
        super().__init__()
        self._params = TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=in_rate,
            audio_out_sample_rate=out_rate,
            audio_in_channels=channels,
            audio_out_channels=channels,
            audio_in_passthrough=True,
            audio_out_auto_silence=False,
            audio_out_end_silence_secs=0,
        )
        self._input: QueueInputTransport | None = None
        self._output: QueueOutputTransport | None = None

    def input(self) -> QueueInputTransport:
        if self._input is None:
            self._input = QueueInputTransport(self._params)
        return self._input

    def output(self) -> QueueOutputTransport:
        if self._output is None:
            self._output = QueueOutputTransport(self._params)
        return self._output

    async def feed(self, pcm: bytes) -> None:
        await self.input().feed(pcm)


class PCMAudioTrack(AudioStreamTrack):
    """AudioStreamTrack that emits queued PCM16 mono audio as WebRTC frames."""

    def __init__(self, queue: asyncio.Queue[bytes], sample_rate: int):
        super().__init__()
        self._queue = queue
        self._sample_rate = sample_rate
        self._timestamp = 0
        self._started_at: float | None = None
        self._stopped = False
        # One Opus packet is 20 ms. Emitting larger frames makes aiortc stamp
        # every packet in the frame with the same RTP timestamp, which the
        # browser decodes as garbled/static audio.
        self._samples_per_frame = max(1, sample_rate // 50)
        self._frame_bytes = self._samples_per_frame * 2
        self._silence = np.zeros((1, self._samples_per_frame), dtype=np.int16)
        self._buffer = bytearray()

    def stop(self):
        self._stopped = True
        super().stop()

    def flush(self):
        self._buffer.clear()

    async def _read_frame(self) -> np.ndarray:
        while len(self._buffer) < self._frame_bytes:
            if self._queue.empty():
                try:
                    chunk = await asyncio.wait_for(self._queue.get(), timeout=0.02)
                except asyncio.TimeoutError:
                    break
            else:
                chunk = self._queue.get_nowait()
            if chunk:
                self._buffer.extend(chunk)

        if len(self._buffer) >= self._frame_bytes:
            data = bytes(self._buffer[: self._frame_bytes])
            del self._buffer[: self._frame_bytes]
            return np.frombuffer(data, dtype=np.int16).reshape(1, -1)

        if not self._buffer:
            return self._silence

        data = bytes(self._buffer)
        self._buffer.clear()
        data = data[: len(data) - (len(data) % 2)]
        frame = np.zeros((1, self._samples_per_frame), dtype=np.int16)
        count = min(len(data) // 2, self._samples_per_frame)
        if count:
            frame[0, :count] = np.frombuffer(data[: count * 2], dtype=np.int16)
        return frame

    async def recv(self):
        if self._stopped:
            raise MediaStreamError("track stopped")
        if self._started_at is None:
            self._started_at = time.monotonic()

        arr = await self._read_frame()
        frame = av.AudioFrame.from_ndarray(arr, format="s16", layout="mono")
        frame.sample_rate = self._sample_rate
        frame.pts = self._timestamp
        frame.time_base = fractions.Fraction(1, self._sample_rate)
        self._timestamp += arr.shape[1]

        # Avoid bursting the entire TTS clip at once.
        target = self._started_at + self._timestamp / self._sample_rate
        delay = target - time.monotonic()
        if delay > 0.003:
            await asyncio.sleep(min(delay, 0.05))
        return frame


class WarmSession:
    """A durable Pipecat pipeline + PCM transport for one client.

    The pipeline outlives individual network bindings (WebRTC peer
    connections or WebSocket clients) so a dropped socket is cheap to
    re-establish: the client reconnects with the same ``client_id`` and
    resumes the running session instead of rebuilding STT/TTS/LLM. It is
    torn down only after ``VOICE_WARM_GRACE_SECS`` idle seconds.
    """

    def __init__(self, client_id: str, cfg: dict[str, Any], opencode_client: Any):
        self.session_id = str(uuid.uuid4())[:8]
        self.client_id = client_id
        self.cfg = cfg
        self.transport = QueueTransport(cfg["in_rate"], cfg["out_rate"], cfg["channels"])
        self.stop_event = asyncio.Event()
        self.task = asyncio.create_task(
            run_transport_session(self.transport, cfg, opencode_client, self.stop_event)
        )
        self.created_at = time.monotonic()
        self.detached_at: float | None = None
        self.closed = False

    def touch(self) -> None:
        self.detached_at = None

    def detach(self) -> None:
        if self.detached_at is None:
            self.detached_at = time.monotonic()

    def expired(self, grace: float) -> bool:
        return (
            self.detached_at is not None
            and (time.monotonic() - self.detached_at) > grace
        )

    def flush_output(self) -> None:
        """Drop stale TTS queued while no client was attached."""
        out = self.transport.output()
        while True:
            try:
                out.byte_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        while True:
            try:
                out.control_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.stop_event.set()
        try:
            await asyncio.wait_for(self.task, timeout=8)
        except Exception:
            self.task.cancel()


class WebRTCBinding:
    """One RTCPeerConnection bound to a WarmSession's transport.

    Closing the binding does not stop the underlying pipeline; it detaches
    it so a reconnect can reattach to the same warm session.
    """

    def __init__(self, warm: WarmSession, on_detach):
        self.pc_id = str(uuid.uuid4())
        self.warm = warm
        self.cfg = warm.cfg
        self.transport = warm.transport
        self.out_track = PCMAudioTrack(self.transport.output().byte_queue, self.cfg["out_rate"])
        self.pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.track_tasks: list[asyncio.Task] = []
        self._closed = False
        self._on_detach = on_detach

        @self.pc.on("track")
        async def on_track(track):
            if track.kind == "audio":
                task = asyncio.create_task(self._consume_track(track))
                self.track_tasks.append(task)

        @self.pc.on("connectionstatechange")
        async def on_state():
            state = self.pc.connectionState
            logger.info(f"WebRTC {self.pc_id} state={state}")
            if state in ("failed", "closed"):
                await self.close()

    async def _consume_track(self, track):
        resampler = av.AudioResampler(
            format="s16", layout="mono", rate=self.cfg["in_rate"]
        )
        try:
            while not self._closed:
                try:
                    frame = await track.recv()
                except MediaStreamError:
                    break
                if frame is None:
                    continue
                resampled = resampler.resample(frame)
                if not isinstance(resampled, list):
                    resampled = [resampled]
                for out_frame in resampled:
                    arr = out_frame.to_ndarray()
                    pcm = arr.astype(np.int16).tobytes()
                    if pcm:
                        await self.transport.feed(pcm)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"WebRTC input track ended: {exc}")

    async def create_answer(self, sdp: str, offer_type: str) -> str:
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=offer_type))
        transceivers = [t for t in self.pc.getTransceivers() if t.kind == "audio"]
        if transceivers:
            transceiver = transceivers[0]
            transceiver.direction = "sendrecv"
            try:
                transceiver.sender.replaceTrack(self.out_track)
            except Exception as exc:
                logger.warning(f"replaceTrack failed: {exc}")
        else:
            self.pc.addTrack(self.out_track)
        logger.info(
            f"WebRTC {self.pc_id} offer accepted "
            f"(audio_transceivers={len(transceivers)}, client={self.warm.client_id})"
        )

        answer = await self.pc.createAnswer()
        await self.pc.setLocalDescription(answer)

        # Wait for host candidates so the SDP answer is usable without trickle ICE.
        if self.pc.iceGatheringState != "complete":
            done = asyncio.Event()

            @self.pc.on("icegatheringstatechange")
            def _ice_state():
                if self.pc.iceGatheringState == "complete":
                    done.set()

            try:
                await asyncio.wait_for(done.wait(), timeout=2.5)
            except asyncio.TimeoutError:
                pass

        local = self.pc.localDescription
        return local.sdp if local else ""

    async def add_candidates(self, candidates: list[dict[str, Any]]) -> None:
        for item in candidates:
            candidate_str = item.get("candidate", "")
            if not candidate_str:
                continue
            if candidate_str.startswith("candidate:"):
                candidate_str = candidate_str[len("candidate:"):]
            try:
                cand = candidate_from_sdp(candidate_str)
                cand.sdpMid = item.get("sdp_mid") or item.get("sdpMid")
                cand.sdpMLineIndex = item.get("sdp_mline_index")
                if cand.sdpMLineIndex is None:
                    cand.sdpMLineIndex = item.get("sdpMLineIndex")
                await self.pc.addIceCandidate(cand)
            except Exception as exc:
                logger.debug(f"addIceCandidate failed: {exc}")

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.out_track.stop()
        for task in self.track_tasks:
            task.cancel()
        try:
            await self.pc.close()
        except Exception:
            pass
        if self._on_detach:
            try:
                self._on_detach(self)
            except Exception:
                pass


def _make_services(cfg: dict[str, Any], opencode_client: Any):
    stt = va.OllamaSTTService(
        base_url=cfg["stt_url"],
        model=cfg["stt_model"],
        language=cfg["stt_language"],
    )
    tts = va.OllamaTTSService(
        base_url=cfg["tts_url"],
        model=cfg["tts_model"],
        voice=cfg["tts_voice"],
        sample_rate=cfg["out_rate"],
    )
    llm = va.OpenCodeLLMService(client=opencode_client)
    context = LLMContext()
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=cfg["vad_stop"])),
            user_turn_strategies=UserTurnStrategies(
                stop=[
                    TurnAnalyzerUserTurnStopStrategy(
                        turn_analyzer=LocalSmartTurnAnalyzerV3()
                    )
                ]
            ),
        ),
    )
    return stt, tts, llm, user_aggregator, assistant_aggregator


async def run_transport_session(
    transport: QueueTransport,
    cfg: dict[str, Any],
    opencode_client: Any,
    stop_event: asyncio.Event,
):
    stt, tts, llm, user_aggregator, assistant_aggregator = _make_services(cfg, opencode_client)
    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            user_aggregator,
            llm,
            tts,
            transport.output(),
            assistant_aggregator,
        ]
    )
    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
    )
    runner = WorkerRunner(handle_sigint=False)

    @worker.event_handler("on_pipeline_error")
    async def on_error(_worker, frame):
        logger.error(f"Voice pipeline error: {getattr(frame, 'error', frame)}")

    await runner.add_workers(worker)

    async def watcher():
        await stop_event.wait()
        await runner.cancel(reason="client disconnected")

    watch_task = asyncio.create_task(watcher())
    try:
        await runner.run()
    finally:
        watch_task.cancel()
        try:
            await watch_task
        except (asyncio.CancelledError, Exception):
            pass


def _server_config() -> dict[str, Any]:
    legacy_url = va._env("VOICE_OLLAMA_BASE_URL", va.DEFAULT_OLLAMA_BASE_URL)
    stt_url = va._env("VOICE_OLLAMA_STT_BASE_URL", legacy_url)
    tts_url = va._env("VOICE_OLLAMA_TTS_BASE_URL", legacy_url)
    return {
        "stt_url": stt_url,
        "tts_url": tts_url,
        "stt_model": va._env("VOICE_OLLAMA_STT_MODEL", va.DEFAULT_STT_MODEL),
        "tts_model": va._env("VOICE_OLLAMA_TTS_MODEL", va.DEFAULT_TTS_MODEL),
        "tts_voice": va._env("VOICE_OLLAMA_TTS_VOICE", va.DEFAULT_TTS_VOICE),
        "stt_language": va._env("VOICE_STT_LANGUAGE", "en"),
        "in_rate": int(va._env("VOICE_AUDIO_IN_SAMPLE_RATE", "16000")),
        "out_rate": int(va._env("VOICE_AUDIO_OUT_SAMPLE_RATE", "24000")),
        "channels": int(va._env("VOICE_AUDIO_CHANNELS", "1")),
        "vad_stop": float(va._env("VOICE_VAD_STOP_SECS", "0.8")),
    }


def create_app(cfg: dict[str, Any], opencode_client: Any) -> FastAPI:
    """Build the audio FastAPI app with warm, resumable sessions.

    Sessions are keyed by a client-supplied ``client_id`` and stay warm for
    ``VOICE_WARM_GRACE_SECS`` after the last socket detaches, so a dropped
    WebRTC/WebSocket connection can be re-established without rebuilding the
    Pipecat pipeline.
    """
    app = FastAPI(title="Mac 1 Voice Agent Audio")
    grace = float(va._env("VOICE_WARM_GRACE_SECS", "90"))
    reaper_interval = float(va._env("VOICE_REAPER_INTERVAL_SECS", "10"))
    warm_sessions: dict[str, WarmSession] = {}
    webrtc_bindings: dict[str, WebRTCBinding] = {}

    def get_warm(client_id: str) -> tuple[WarmSession, bool]:
        existing = warm_sessions.get(client_id)
        if existing is not None and not existing.closed and not existing.expired(grace):
            return existing, True
        if existing is not None:
            warm_sessions.pop(client_id, None)
            asyncio.create_task(existing.close())
        warm = WarmSession(client_id, cfg, opencode_client)
        warm_sessions[client_id] = warm
        logger.info(f"Warm voice session created for client {client_id}")
        return warm, False

    async def reaper():
        while True:
            await asyncio.sleep(reaper_interval)
            for cid, warm in list(warm_sessions.items()):
                if warm.expired(grace):
                    logger.info(
                        f"Reaping warm voice session {cid} after {grace}s detached"
                    )
                    warm_sessions.pop(cid, None)
                    webrtc_bindings.pop(cid, None)
                    await warm.close()

    @app.on_event("startup")
    async def _startup():
        app.state.reaper = asyncio.create_task(reaper())

    @app.on_event("shutdown")
    async def _shutdown():
        task = getattr(app.state, "reaper", None)
        if task:
            task.cancel()
        for warm in list(warm_sessions.values()):
            await warm.close()

    @app.get("/healthz")
    async def healthz():
        now = time.monotonic()
        return {
            "ok": True,
            "transports": ["webrtc", "websocket"],
            "warm_grace_secs": grace,
            "warm_sessions": [
                {
                    "client_id": cid,
                    "session_id": warm.session_id,
                    "attached": warm.detached_at is None,
                    "age_secs": round(now - warm.created_at, 1),
                    "detached_secs": (
                        None
                        if warm.detached_at is None
                        else round(now - warm.detached_at, 1)
                    ),
                }
                for cid, warm in warm_sessions.items()
            ],
            "webrtc_bindings": len(webrtc_bindings),
        }

    @app.post("/api/offer")
    async def offer(request: Request):
        try:
            data = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid json: {exc}")
        sdp = data.get("sdp")
        offer_type = data.get("type", "offer")
        if not sdp:
            raise HTTPException(status_code=400, detail="missing sdp")
        client_id = str(data.get("client_id") or f"anon-{uuid.uuid4()}")
        warm, resumed = get_warm(client_id)

        # A reconnect replaces any prior binding for this client.
        old = webrtc_bindings.get(client_id)
        if old is not None:
            await old.close()

        def _on_detach(binding: WebRTCBinding) -> None:
            if webrtc_bindings.get(client_id) is binding:
                warm.detach()

        binding = WebRTCBinding(warm, _on_detach)
        webrtc_bindings[client_id] = binding
        warm.touch()
        warm.flush_output()
        try:
            answer_sdp = await binding.create_answer(sdp, offer_type)
        except Exception as exc:
            webrtc_bindings.pop(client_id, None)
            await binding.close()
            if not resumed:
                warm_sessions.pop(client_id, None)
                await warm.close()
            logger.exception(f"WebRTC offer failed: {exc}")
            raise HTTPException(status_code=500, detail=f"webrtc error: {exc}")
        return {
            "sdp": answer_sdp,
            "type": "answer",
            "pc_id": binding.pc_id,
            "client_id": client_id,
            "resumed": resumed,
        }

    @app.patch("/api/offer")
    async def offer_patch(request: Request):
        try:
            data = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid json: {exc}")
        pc_id = data.get("pc_id")
        binding = next(
            (b for b in webrtc_bindings.values() if b.pc_id == pc_id), None
        )
        if not binding:
            raise HTTPException(status_code=404, detail="unknown pc_id")
        await binding.add_candidates(data.get("candidates", []))
        return {"status": "success"}

    @app.delete("/api/offer")
    async def offer_delete(request: Request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        pc_id = data.get("pc_id")
        client_id = data.get("client_id")
        binding = None
        if pc_id:
            binding = next(
                (b for b in webrtc_bindings.values() if b.pc_id == pc_id), None
            )
        if binding is not None:
            for cid, b in list(webrtc_bindings.items()):
                if b is binding:
                    webrtc_bindings.pop(cid, None)
                    client_id = client_id or cid
            await binding.close()
        warm = warm_sessions.pop(client_id, None) if client_id else None
        if warm is not None:
            await warm.close()
        return {"status": "closed", "client_id": client_id}

    @app.websocket("/ws")
    async def websocket_audio(ws: WebSocket):
        await ws.accept()
        client_id = ws.query_params.get("client_id") or f"ws-{uuid.uuid4()}"
        warm, _resumed = get_warm(client_id)
        warm.touch()
        warm.flush_output()
        transport = warm.transport
        detached = asyncio.Event()

        async def sender():
            out = transport.output()
            try:
                while not detached.is_set():
                    audio_task = asyncio.create_task(out.byte_queue.get())
                    control_task = asyncio.create_task(out.control_queue.get())
                    done, pending = await asyncio.wait(
                        {audio_task, control_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    for task in pending:
                        try:
                            await task
                        except (asyncio.CancelledError, Exception):
                            pass
                    if audio_task in done:
                        await ws.send_bytes(audio_task.result())
                    if control_task in done:
                        await ws.send_text(control_task.result())
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        send_task = asyncio.create_task(sender())
        try:
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    break
                data = message.get("bytes")
                if data is not None:
                    await transport.feed(data)
                elif message.get("text") == "ping":
                    await ws.send_text("pong")
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.debug(f"WebSocket client ended: {exc}")
        finally:
            detached.set()
            send_task.cancel()
            try:
                await send_task
            except (asyncio.CancelledError, Exception):
                pass
            # Keep the pipeline warm for a fast resume instead of tearing it down.
            if webrtc_bindings.get(client_id) is None:
                warm.detach()
            try:
                await ws.close()
            except Exception:
                pass

    return app


async def run_agent_web() -> None:
    """Run the voice agent as a FastAPI WebRTC + WebSocket audio server."""
    cfg = _server_config()
    opencode_client = va.OpenCodeClient(
        base_url=os.environ.get("VOICE_OPENCODE_URL", ""),
        session_id=os.environ.get("VOICE_OPENCODE_SESSION_ID", ""),
        model=va._env("VOICE_OPENCODE_MODEL", va.DEFAULT_OPENCODE_MODEL),
        title=va._env("VOICE_OPENCODE_TITLE", "Voice Agent"),
        instruction=va._env("VOICE_OPENCODE_INSTRUCTION", va.DEFAULT_OPENCODE_INSTRUCTION),
        timeout=float(va._env("VOICE_OPENCODE_TIMEOUT", "120")),
        directory=os.environ.get("VOICE_OPENCODE_DIRECTORY") or str(va.Path.home()),
    )
    await opencode_client.start()
    logger.info(
        f"Voice web agent ready: stt={cfg['stt_model']}@{cfg['stt_url']} "
        f"tts={cfg['tts_model']}@{cfg['tts_url']} opencode={opencode_client._base_url} "
        f"session={opencode_client._session_id}"
    )

    app = create_app(cfg, opencode_client)

    port = int(os.environ.get("VOICE_WEB_PORT", "8765"))
    host = os.environ.get("VOICE_WEB_HOST", "0.0.0.0")
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="info",
            access_log=False,
            ws="websockets",
        )
    )
    try:
        await server.serve()
    finally:
        await opencode_client.close()
