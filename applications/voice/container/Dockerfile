# Image for the in-cluster half of the voice application.
#
# Build from the application directory so both src/ and files/ are in context:
#   docker build -f container/Dockerfile -t ghcr.io/global-cloudwork/voice-platform:0.1.0 .
#
# The image carries BOTH servers plus the browser UI:
#   * voice_web.py     — WebRTC + WebSocket PCM audio API (port 8765)
#   * control_server.py — serves index.html, proxies /api and /ws (port 8787)
#
# It intentionally does NOT run voice_agent.py's microphone loop. Python 3.12 is
# required by pipecat's local-smart-turn analyzer.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# portaudio is needed because voice_web.py imports voice_agent, which imports
# pipecat.transports.local.audio at module load even though the network
# transport never opens an audio device.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      portaudio19-dev libsndfile1 ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY src/requirements.txt ./requirements.txt
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY src/control_server.py src/voice_web.py src/voice_agent.py src/tts_proxy.py ./
COPY files/index.html ./index.html

# The Deployments run as UID 1000 with a read-only root filesystem.
RUN useradd -u 1000 -m -s /usr/sbin/nologin voice

USER 1000
EXPOSE 8787 8765

CMD ["python", "control_server.py"]
