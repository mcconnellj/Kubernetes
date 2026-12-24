"""Mac-local voice agent using Pipecat, Ollama speech, and OpenCode.

Audio path:
    microphone -> Pipecat (Silero VAD + Smart Turn) -> Ollama STT
    -> OpenCode session (with its MCP tools, including Freefall)
    -> Ollama Phonon TTS -> speakers

Ollama is used only through its native OpenAI-compatible audio endpoints:
    POST /v1/audio/transcriptions
    POST /v1/audio/speech

OpenCode is the agent backend. Its background service owns sessions, tools,
and MCP servers; this process only sends prompts and reads spoken replies.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
from loguru import logger

from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import (
    LocalSmartTurnAnalyzerV3,
)
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    ErrorFrame,
    Frame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TTSAudioRawFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.llm_service import LLMService
from pipecat.services.settings import LLMSettings, TTSSettings
from pipecat.services.tts_service import TTSService
from pipecat.services.whisper.base_stt import BaseWhisperSTTService
from pipecat.transcriptions.language import Language
from pipecat.transports.local.audio import LocalAudioTransport, LocalAudioTransportParams
from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.workers.runner import WorkerRunner

# ---------------------------------------------------------------------------
# Configuration (environment variables, optionally seeded from voice.env)
# ---------------------------------------------------------------------------

DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_STT_MODEL = "lfm3-omni"
DEFAULT_TTS_MODEL = "phonon"
DEFAULT_TTS_VOICE = "default"
DEFAULT_OPENCODE_MODEL = "openrouter/deepseek/deepseek-v4.1-flash"
DEFAULT_OPENCODE_INSTRUCTION = (
    "You are receiving a spoken request through a voice assistant. "
    "Reply in concise plain text suitable for text-to-speech: no markdown, "
    "no code fences, no tables, and never use shell commands such as say or "
    "afplay to speak. Use tools only when needed to complete the request."
)


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def _split_model(value: str) -> tuple[str, str] | None:
    """Split ``provider/model-id`` into the OpenCode Model.Ref parts."""
    value = value.strip()
    if not value:
        return None
    if "/" not in value:
        return None
    provider, model_id = value.split("/", 1)
    if not provider or not model_id:
        return None
    return provider, model_id


def _speech_friendly(text: str) -> str:
    """Trim markdown-ish formatting so TTS sounds natural."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", text)
    text = re.sub(r"(?m)^\s*[-*+]\s+", "", text)
    text = text.replace("**", "").replace("__", "")
    text = text.replace("`", "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _split_for_speech(text: str, limit: int = 4000) -> list[str]:
    """Split long text into chunks Ollama's /v1/audio/speech accepts."""
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(". ", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut < limit // 4:
            cut = limit
        chunks.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


# ---------------------------------------------------------------------------
# Ollama native speech services
# ---------------------------------------------------------------------------


@dataclass
class OllamaSTTSettings(BaseWhisperSTTService.Settings):
    pass


class OllamaSTTService(BaseWhisperSTTService):
    """Speech-to-text through Ollama's /v1/audio/transcriptions endpoint."""

    Settings = OllamaSTTSettings
    _settings: Settings

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_OLLAMA_BASE_URL,
        model: str = DEFAULT_STT_MODEL,
        language: str = "en",
        **kwargs: Any,
    ) -> None:
        language_value = _normalise_language(language)
        default_settings = self.Settings(
            model=model,
            language=language_value,
            prompt=None,
            temperature=None,
        )
        super().__init__(
            api_key="ollama",
            base_url=base_url,
            settings=default_settings,
            **kwargs,
        )

    async def _transcribe(self, audio: bytes) -> Any:
        model = self._settings.model
        lang = self._settings.language
        if isinstance(lang, Language):
            lang = lang.value
        if isinstance(lang, str):
            lang = lang.split("-")[0]
        kwargs: dict[str, Any] = {
            "file": ("audio.wav", audio, "audio/wav"),
            "model": model,
            "response_format": "json",
        }
        if lang:
            kwargs["language"] = lang
        return await self._client.audio.transcriptions.create(**kwargs)


def _normalise_language(value: str) -> Language:
    value = value.strip().lower()
    if value in ("en", "en-us", "en_us"):
        return Language.EN
    try:
        return Language(value)
    except Exception:
        return Language.EN


@dataclass
class OllamaTTSSettings(TTSSettings):
    pass


class OllamaTTSService(TTSService):
    """Text-to-speech through Ollama's /v1/audio/speech endpoint."""

    Settings = OllamaTTSSettings
    _settings: Settings

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_OLLAMA_BASE_URL,
        model: str = DEFAULT_TTS_MODEL,
        voice: str = DEFAULT_TTS_VOICE,
        sample_rate: int = 24000,
        **kwargs: Any,
    ) -> None:
        default_settings = self.Settings(
            model=model,
            voice=voice,
            language=None,
        )
        super().__init__(
            sample_rate=sample_rate,
            push_start_frame=True,
            push_stop_frames=True,
            max_consecutive_zero_audio_contexts=0,
            settings=default_settings,
            **kwargs,
        )
        self._base_url = base_url.rstrip("/")
        self._http: aiohttp.ClientSession | None = None

    async def cleanup(self) -> None:
        await super().cleanup()
        if self._http is not None:
            await self._http.close()
            self._http = None

    async def start(self, frame: Any) -> None:
        await super().start(frame)
        if self._http is None:
            self._http = aiohttp.ClientSession()

    async def run_tts(self, text: str, context_id: str):
        if self._http is None:
            self._http = aiohttp.ClientSession()
        model = self._settings.model or DEFAULT_TTS_MODEL
        voice = self._settings.voice or DEFAULT_TTS_VOICE
        chunks = _split_for_speech(_speech_friendly(text))
        if not chunks:
            return
        reported_usage = False
        for chunk in chunks:
            payload = {
                "model": model,
                "input": chunk,
                "voice": voice,
                "response_format": "pcm",
            }
            stream_started = False
            for attempt in range(2):
                try:
                    async with self._http.post(
                        f"{self._base_url}/audio/speech",
                        json=payload,
                    ) as response:
                        if response.status != 200:
                            error = (await response.text())[:300]
                            yield ErrorFrame(
                                error=f"Ollama TTS failed ({response.status}): {error}"
                            )
                            return
                        if not reported_usage:
                            await self.start_tts_usage_metrics(text)
                            reported_usage = True
                        chunk_size = self.chunk_size or 4096
                        async for audio_chunk in response.content.iter_chunked(chunk_size):
                            if not audio_chunk:
                                continue
                            stream_started = True
                            await self.stop_ttfb_metrics()
                            yield TTSAudioRawFrame(
                                audio_chunk,
                                24000,
                                1,
                                context_id=context_id,
                            )
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # pragma: no cover - defensive
                    if attempt == 0 and not stream_started:
                        logger.warning(f"Ollama TTS connection failed; retrying: {exc}")
                        await asyncio.sleep(0.5)
                        continue
                    logger.warning(f"Ollama TTS request failed: {exc}")
                    yield ErrorFrame(error=f"Ollama TTS request failed: {exc}")
                    return


# ---------------------------------------------------------------------------
# OpenCode client and Pipecat LLM bridge
# ---------------------------------------------------------------------------


class OpenCodeError(RuntimeError):
    def __init__(self, status: int | None, message: str) -> None:
        super().__init__(f"OpenCode API error ({status}): {message}")
        self.status = status
        self.message = message


class OpenCodeClient:
    """Minimal OpenCode v2 HTTP client for a persistent voice session."""

    def __init__(
        self,
        *,
        base_url: str = "",
        session_id: str = "",
        model: str = DEFAULT_OPENCODE_MODEL,
        title: str = "Voice Agent",
        instruction: str = DEFAULT_OPENCODE_INSTRUCTION,
        timeout: float = 120.0,
        state_dir: Path | None = None,
        directory: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._session_id = session_id
        self._model = model
        self._title = title
        self._instruction = instruction
        self._timeout = timeout
        self._state_dir = state_dir or Path.home() / ".local/share/global-cloudwork-voice"
        self._directory = directory
        self._password = ""
        self._auth_header = ""
        self._http: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        self._http = aiohttp.ClientSession()
        if not self._base_url:
            self._base_url = await self._discover_url()
        self._load_password()
        await self._ensure_session()

    async def close(self) -> None:
        if self._http is not None:
            await self._http.close()
            self._http = None

    async def _discover_url(self) -> str:
        explicit = os.environ.get("VOICE_OPENCODE_URL", "").strip()
        if explicit:
            return explicit.rstrip("/")
        binary = os.environ.get("OPENCODE_BIN") or shutil.which("opencode")
        if not binary:
            candidate = Path.home() / ".opencode/bin/opencode"
            if candidate.exists():
                binary = str(candidate)
        if binary:
            try:
                proc = await asyncio.create_subprocess_exec(
                    binary,
                    "service",
                    "status",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8)
                match = re.search(rb"https?://[^\s]+", stdout)
                if match:
                    return match.group(0).decode().rstrip("/")
            except Exception as exc:
                logger.warning(f"OpenCode service discovery failed: {exc}")
        return "http://127.0.0.1:49374"

    def _load_password(self) -> None:
        service_file = Path.home() / ".config/opencode/service.json"
        if service_file.exists():
            try:
                data = json.loads(service_file.read_text(encoding="utf-8"))
                self._password = str(data.get("password", ""))
            except Exception as exc:
                logger.warning(f"Could not read OpenCode service.json: {exc}")
        if self._password:
            token = base64.b64encode(f"opencode:{self._password}".encode()).decode()
            self._auth_header = f"Basic {token}"

    def _state_file(self) -> Path:
        return self._state_dir / "opencode-session.json"

    def _load_saved_session(self) -> str:
        if self._session_id:
            return self._session_id
        path = self._state_file()
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return str(data.get("session_id", ""))
            except Exception:
                return ""
        return ""

    def _save_session(self, session_id: str) -> None:
        try:
            self._state_dir.mkdir(parents=True, exist_ok=True)
            self._state_file().write_text(
                json.dumps({"session_id": session_id}), encoding="utf-8"
            )
        except Exception as exc:
            logger.warning(f"Could not save OpenCode session id: {exc}")

    def _headers(self) -> dict[str, str]:
        return {"Authorization": self._auth_header} if self._auth_header else {}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        if self._http is None:
            self._http = aiohttp.ClientSession()
        url = f"{self._base_url}{path}"
        request_timeout = aiohttp.ClientTimeout(total=timeout) if timeout else None
        async with self._http.request(
            method,
            url,
            headers=self._headers(),
            json=json_body,
            timeout=request_timeout,
        ) as response:
            raw = await response.read()
            if response.status == 204:
                return None
            try:
                data = json.loads(raw) if raw else None
            except Exception:
                data = raw.decode("utf-8", "replace")
            if response.status >= 400:
                raise OpenCodeError(response.status, str(data)[:500])
            return data

    async def _ensure_session(self) -> None:
        saved = self._load_saved_session()
        if saved:
            try:
                await self._request("GET", f"/api/session/{saved}", timeout=10)
                self._session_id = saved
                logger.info(f"Using OpenCode session {saved}")
                return
            except OpenCodeError as exc:
                if exc.status != 404:
                    raise
                logger.info(f"Saved OpenCode session {saved} no longer exists")
            except Exception as exc:
                logger.warning(f"Could not verify saved OpenCode session: {exc}")
        payload: dict[str, Any] = {"title": self._title}
        if self._directory:
            payload["location"] = {"directory": self._directory}
        model = _split_model(self._model)
        if model:
            payload["model"] = {"providerID": model[0], "id": model[1]}
        data = await self._request("POST", "/api/session", json_body=payload, timeout=20)
        session_id = data["data"]["id"]
        self._session_id = session_id
        self._save_session(session_id)
        logger.info(f"Created OpenCode session {session_id}")

    async def create_temporary_session(self, title: str) -> str:
        payload: dict[str, Any] = {"title": title}
        model = _split_model(self._model)
        if model:
            payload["model"] = {"providerID": model[0], "id": model[1]}
        data = await self._request("POST", "/api/session", json_body=payload, timeout=20)
        return data["data"]["id"]

    async def delete_session(self, session_id: str) -> None:
        try:
            await self._request("DELETE", f"/api/session/{session_id}", timeout=10)
        except Exception:
            pass

    async def _messages(self, session_id: str) -> list[dict[str, Any]]:
        # Fetch the newest messages; an ascending limited page misses new
        # replies once a long-running voice session exceeds the page size.
        data = await self._request(
            "GET",
            f"/api/session/{session_id}/message?order=desc&limit=200",
            timeout=15,
        )
        return list(reversed((data or {}).get("data", [])))

    @staticmethod
    def _assistant_text(messages: list[dict[str, Any]], after: int) -> str:
        parts: list[str] = []
        for message in messages:
            if message.get("type") != "assistant":
                continue
            created = int(message.get("time", {}).get("created", 0))
            if created + 50 < after:
                continue
            for part in message.get("content", []):
                if part.get("type") == "text":
                    text = str(part.get("text", "")).strip()
                    if text:
                        parts.append(text)
        return "\n".join(parts).strip()

    async def prompt_in_session(
        self, session_id: str, text: str, *, timeout: float | None = None
    ) -> str:
        payload: dict[str, Any] = {"text": text}
        reply_payload = await self._request(
            "POST", f"/api/session/{session_id}/prompt", json_body=payload, timeout=20
        )
        item = (reply_payload or {}).get("data", {})
        after = int(item.get("time", {}).get("created", 0)) or int(time.time() * 1000)
        limit = timeout if timeout is not None else self._timeout
        try:
            await self._request(
                "POST",
                f"/api/experimental/session/{session_id}/wait",
                timeout=limit,
            )
        except asyncio.TimeoutError:
            await self.interrupt(session_id)
            return "OpenCode is taking too long, so I stopped that request."
        messages = await self._messages(session_id)
        reply = self._assistant_text(messages, after)
        if not reply:
            # If an assistant message ended with an error, surface something useful.
            for message in reversed(messages):
                if message.get("type") == "assistant" and message.get("time", {}).get(
                    "created", 0
                ) >= after - 50:
                    error = message.get("error")
                    if error:
                        return "OpenCode reported an error while working on that."
                    break
            return "I finished that, but OpenCode returned no spoken reply."
        return reply

    async def ask(self, text: str) -> str:
        await self._ensure_session()
        assert self._session_id
        prompt = f"{self._instruction}\n\n{text}" if self._instruction else text
        reply = await self.prompt_in_session(self._session_id, prompt)
        return _speech_friendly(reply) or reply

    async def interrupt(self, session_id: str | None = None) -> None:
        sid = session_id or self._session_id
        if not sid:
            return
        try:
            await self._request("POST", f"/api/session/{sid}/interrupt", timeout=5)
        except Exception:
            pass


class OpenCodeLLMService(LLMService):
    """Pipecat LLM service that delegates each turn to OpenCode."""

    def __init__(self, *, client: OpenCodeClient, **kwargs: Any) -> None:
        settings = LLMSettings(
            model="opencode",
            system_instruction=None,
            temperature=None,
            max_tokens=None,
            top_p=None,
            top_k=None,
            frequency_penalty=None,
            presence_penalty=None,
            seed=None,
            filter_incomplete_user_turns=None,
            user_turn_completion_config=None,
            use_provider_thinking_default=False,
            extensions=[],
        )
        super().__init__(settings=settings, **kwargs)
        self._client = client
        self._response_task: asyncio.Task[None] | None = None

    @staticmethod
    def _latest_user_text(context: LLMContext) -> str:
        for message in reversed(context.get_messages()):
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                texts = [
                    str(part.get("text", ""))
                    for part in content
                    if isinstance(part, dict) and part.get("type") == "text"
                ]
                joined = " ".join(t for t in texts if t).strip()
                if joined:
                    return joined
        return ""

    async def _cancel_response_task(self) -> None:
        task = self._response_task
        self._response_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame):
            await self._cancel_response_task()
            self._response_task = self.create_task(
                self._respond(frame.context, direction)
            )
        elif isinstance(frame, InterruptionFrame):
            await self._cancel_response_task()
            await self._client.interrupt()
            await self.push_frame(frame, direction)
        else:
            await self.push_frame(frame, direction)

    async def _respond(self, context: LLMContext, direction: FrameDirection) -> None:
        text = self._latest_user_text(context)
        if not text:
            return
        try:
            reply = await self._client.ask(text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(f"OpenCode request failed: {exc}")
            reply = "Sorry, I could not reach OpenCode just now."
        if not reply:
            reply = "I do not have a reply for that."
        try:
            await self.push_frame(LLMFullResponseStartFrame(), direction)
            await self.push_frame(LLMTextFrame(reply), direction)
            await self.push_frame(LLMFullResponseEndFrame(), direction)
        except asyncio.CancelledError:
            raise


# ---------------------------------------------------------------------------
# Audio devices and pipeline
# ---------------------------------------------------------------------------


def _audio_devices() -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None]:
    import pyaudio

    audio = pyaudio.PyAudio()
    devices: list[dict[str, Any]] = []
    default_in = None
    default_out = None
    try:
        try:
            default_in = audio.get_default_input_device_info()
        except OSError:
            default_in = None
        try:
            default_out = audio.get_default_output_device_info()
        except OSError:
            default_out = None
        for index in range(audio.get_device_count()):
            try:
                info = audio.get_device_info_by_index(index)
            except Exception:
                continue
            devices.append(
                {
                    "index": index,
                    "name": str(info.get("name", "")),
                    "inputs": int(info.get("maxInputChannels", 0)),
                    "outputs": int(info.get("maxOutputChannels", 0)),
                    "rate": int(info.get("defaultSampleRate", 0)),
                }
            )
    finally:
        audio.terminate()
    return devices, default_in, default_out


def _resolve_device_index(
    audio: Any, name: str, *, want_input: bool
) -> int | None:
    if not name:
        return None
    needle = name.casefold()
    for index in range(audio.get_device_count()):
        try:
            info = audio.get_device_info_by_index(index)
        except Exception:
            continue
        if needle not in str(info.get("name", "")).casefold():
            continue
        if want_input and int(info.get("maxInputChannels", 0)) < 1:
            continue
        if not want_input and int(info.get("maxOutputChannels", 0)) < 1:
            continue
        return index
    return None


async def _wait_for_input_device(input_name: str) -> tuple[int | None, int | None]:
    import pyaudio

    logged = False
    while True:
        audio = pyaudio.PyAudio()
        try:
            in_index = _resolve_device_index(audio, input_name, want_input=True) if input_name else None
            out_name = os.environ.get("VOICE_OUTPUT_DEVICE", "")
            out_index = _resolve_device_index(audio, out_name, want_input=False) if out_name else None
            try:
                default_in = audio.get_default_input_device_info()
            except OSError:
                default_in = None
            if default_in or in_index is not None:
                if not logged:
                    logger.info(
                        "Audio input ready: "
                        + (str(default_in.get("name")) if default_in else input_name)
                    )
                return in_index, out_index
        finally:
            audio.terminate()
        if not logged:
            logger.warning(
                "No audio input device detected. Waiting for Bluetooth headphones or another microphone..."
            )
            logged = True
        await asyncio.sleep(5)


async def run_agent() -> None:
    legacy_url = _env("VOICE_OLLAMA_BASE_URL", DEFAULT_OLLAMA_BASE_URL)
    stt_url = _env("VOICE_OLLAMA_STT_BASE_URL", legacy_url)
    tts_url = _env("VOICE_OLLAMA_TTS_BASE_URL", legacy_url)
    stt_model = _env("VOICE_OLLAMA_STT_MODEL", DEFAULT_STT_MODEL)
    tts_model = _env("VOICE_OLLAMA_TTS_MODEL", DEFAULT_TTS_MODEL)
    tts_voice = _env("VOICE_OLLAMA_TTS_VOICE", DEFAULT_TTS_VOICE)
    in_rate = int(_env("VOICE_AUDIO_IN_SAMPLE_RATE", "16000"))
    out_rate = int(_env("VOICE_AUDIO_OUT_SAMPLE_RATE", "24000"))
    channels = int(_env("VOICE_AUDIO_CHANNELS", "1"))
    vad_stop = float(_env("VOICE_VAD_STOP_SECS", "0.8"))
    input_name = os.environ.get("VOICE_INPUT_DEVICE", "")
    output_name = os.environ.get("VOICE_OUTPUT_DEVICE", "")

    input_index, output_index = await _wait_for_input_device(input_name)
    if output_name and output_index is None:
        logger.warning(f"No output device matching {output_name!r}; using default output")

    client = OpenCodeClient(
        base_url=os.environ.get("VOICE_OPENCODE_URL", ""),
        session_id=os.environ.get("VOICE_OPENCODE_SESSION_ID", ""),
        model=_env("VOICE_OPENCODE_MODEL", DEFAULT_OPENCODE_MODEL),
        title=_env("VOICE_OPENCODE_TITLE", "Voice Agent"),
        instruction=_env("VOICE_OPENCODE_INSTRUCTION", DEFAULT_OPENCODE_INSTRUCTION),
        timeout=float(_env("VOICE_OPENCODE_TIMEOUT", "120")),
        directory=os.environ.get("VOICE_OPENCODE_DIRECTORY") or str(Path.home()),
    )
    await client.start()
    logger.info(
        f"Voice agent ready: stt={stt_model}@{stt_url} tts={tts_model}@{tts_url} "
        f"voice={tts_voice} opencode={client._base_url} session={client._session_id}"
    )

    transport = LocalAudioTransport(
        LocalAudioTransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=in_rate,
            audio_out_sample_rate=out_rate,
            audio_in_channels=channels,
            audio_out_channels=channels,
            input_device_index=input_index,
            output_device_index=output_index,
        )
    )
    stt = OllamaSTTService(
        base_url=stt_url,
        model=stt_model,
        language=_env("VOICE_STT_LANGUAGE", "en"),
    )
    tts = OllamaTTSService(
        base_url=tts_url,
        model=tts_model,
        voice=tts_voice,
        sample_rate=out_rate,
    )
    llm = OpenCodeLLMService(client=client)
    context = LLMContext()
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=SileroVADAnalyzer(
                params=VADParams(stop_secs=vad_stop),
            ),
            user_turn_strategies=UserTurnStrategies(
                stop=[
                    TurnAnalyzerUserTurnStopStrategy(
                        turn_analyzer=LocalSmartTurnAnalyzerV3()
                    )
                ]
            ),
        ),
    )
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
    runner = WorkerRunner(handle_sigint=True)
    await runner.add_workers(worker)
    try:
        await runner.run()
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# Self-test (no microphone required)
# ---------------------------------------------------------------------------


async def self_test() -> None:
    legacy_url = _env("VOICE_OLLAMA_BASE_URL", DEFAULT_OLLAMA_BASE_URL)
    stt_url = _env("VOICE_OLLAMA_STT_BASE_URL", legacy_url).rstrip("/")
    tts_url = _env("VOICE_OLLAMA_TTS_BASE_URL", legacy_url).rstrip("/")
    stt_model = _env("VOICE_OLLAMA_STT_MODEL", DEFAULT_STT_MODEL)
    tts_model = _env("VOICE_OLLAMA_TTS_MODEL", DEFAULT_TTS_MODEL)
    tts_voice = _env("VOICE_OLLAMA_TTS_VOICE", DEFAULT_TTS_VOICE)
    oc_model = _env("VOICE_OPENCODE_MODEL", DEFAULT_OPENCODE_MODEL)

    print(f"Ollama STT URL: {stt_url}")
    print(f"Ollama TTS URL: {tts_url}")
    print(f"STT model: {stt_model} | TTS model: {tts_model} | voice: {tts_voice}")
    print(f"OpenCode model: {oc_model}")

    devices, default_in, default_out = _audio_devices()
    print(
        "Audio input: "
        + (str(default_in.get("name")) if default_in else "NONE (connect Bluetooth headphones)")
    )
    print(
        "Audio output: "
        + (str(default_out.get("name")) if default_out else "NONE")
    )
    for dev in devices:
        print(
            f"  audio device {dev['index']}: {dev['name']} "
            f"(in={dev['inputs']}, out={dev['outputs']}, rate={dev['rate']})"
        )

    async with aiohttp.ClientSession() as session:
        test_text = "Voice pipeline self test. One two three."
        payload = {
            "model": tts_model,
            "input": test_text,
            "voice": tts_voice,
            "response_format": "wav",
        }
        async with session.post(
            f"{tts_url}/audio/speech", json=payload, timeout=aiohttp.ClientTimeout(total=60)
        ) as response:
            wav = await response.read()
            if response.status != 200:
                raise RuntimeError(f"TTS failed ({response.status}): {wav[:300]!r}")
        print(f"TTS OK: {len(wav)} bytes WAV")
        form = aiohttp.FormData()
        form.add_field("model", stt_model)
        form.add_field("response_format", "json")
        form.add_field("language", _env("VOICE_STT_LANGUAGE", "en").split("-")[0])
        form.add_field("file", wav, filename="selftest.wav", content_type="audio/wav")
        async with session.post(
            f"{stt_url}/audio/transcriptions",
            data=form,
            timeout=aiohttp.ClientTimeout(total=120),
        ) as response:
            raw = await response.text()
            if response.status != 200:
                raise RuntimeError(f"STT failed ({response.status}): {raw[:300]}")
            transcript = json.loads(raw).get("text", "")
        print(f"STT OK: {transcript!r}")
        if not transcript.strip():
            raise RuntimeError("STT returned an empty transcript")

    client = OpenCodeClient(
        base_url=os.environ.get("VOICE_OPENCODE_URL", ""),
        model=oc_model,
        title="Voice agent self-test",
        instruction=DEFAULT_OPENCODE_INSTRUCTION,
        timeout=float(_env("VOICE_OPENCODE_TIMEOUT", "120")),
    )
    await client.start()
    temp_session = None
    try:
        temp_session = await client.create_temporary_session("Voice agent self-test")
        reply = await client.prompt_in_session(
            temp_session,
            "Do not use tools or shell. Reply with only the exact text: Voice link ready.",
            timeout=60,
        )
        print(f"OpenCode OK ({client._base_url}): {reply!r}")
        if not reply.strip():
            raise RuntimeError("OpenCode returned an empty reply")
    finally:
        if temp_session:
            await client.delete_session(temp_session)
        await client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Pipecat + Ollama + OpenCode voice agent")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Test Ollama speech/transcription, OpenCode, and list audio devices without starting the microphone loop.",
    )
    parser.add_argument(
        "--web",
        action="store_true",
        help="Run the WebRTC + WebSocket phone audio server instead of local audio devices.",
    )
    args = parser.parse_args()
    if args.self_test:
        asyncio.run(self_test())
        return
    transport = os.environ.get("VOICE_TRANSPORT", "local").strip().lower()
    if args.web or transport in ("web", "webrtc", "websocket", "webrtc,websocket", "websocket,webrtc"):
        from voice_web import run_agent_web

        asyncio.run(run_agent_web())
        return
    asyncio.run(run_agent())


if __name__ == "__main__":
    main()
