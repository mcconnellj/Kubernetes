# voice

The Mac 1 voice assistant, stored as a first-class GitOps application instead of
living loose under `~/.local/share/global-cloudwork-voice/`.

## Layout

```
applications/voice/
├── config.json                     # ApplicationSet input (enabled, namespace, versions)
├── Chart.yaml                      # authoring chart
├── values.yaml                     # authoring values
├── README.md                       # this file
├── src/                            # the application source, stored here
│   ├── control_server.py           # UI + /api + /ws proxy          (8787)
│   ├── voice_web.py                # WebRTC + WebSocket PCM audio   (8765)
│   ├── voice_agent.py              # Pipecat pipeline + Ollama/OpenCode services
│   ├── tts_proxy.py                # LAN forwarder to Mac 2's Ollama
│   ├── run-voice-agent.sh          # host launcher
│   ├── voice-agent-control.sh      # macOS LaunchAgent control
│   └── requirements.txt            # image dependencies
├── files/
│   └── index.html                  # browser UI (mounted from a ConfigMap)
├── container/
│   └── Dockerfile                  # builds both servers + the UI
├── examples/
│   └── secret.yaml.example         # OpenCode service password (not a template)
├── templates/                      # the chart
│   ├── configmap-web.yaml          # index.html
│   ├── deployment-audio.yaml       # voice_web.py
│   ├── service-audio.yaml
│   ├── deployment-web.yaml         # control_server.py
│   ├── service-web.yaml
│   ├── pvc-state.yaml              # warm-session + OpenCode session state
│   └── httproute.yaml              # shared Gateway exposure
└── releases/0.1.0/                 # immutable copy hydrated by the Source Hydrator
```

`releases/<version>/` is the immutable source Argo CD hydrates; the top-level
`Chart.yaml`/`values.yaml` are the authoring copy, matching the `traefik`
convention. Bump `version` and `config.json.versions` together.

## What runs in-cluster vs. what must stay on the host

The voice assistant is really two systems: a **network audio path** (pure bytes
in, bytes out) and a **microphone + local agent path** (macOS devices, TCC
permissions, LaunchAgents). Only the first containerizes cleanly.

| Piece | Where | Why |
| --- | --- | --- |
| `voice_web.py` audio API (8765) | **In-cluster** | Consumes/produces PCM16 over WebRTC and WebSocket. No audio device is opened, so it is a normal networked Python service. |
| `control_server.py` static UI + `/api` + `/ws` proxy | **In-cluster (partial)** | Serving `index.html` and proxying to the audio API work anywhere. Its `/api/agent` play/pause/stop/mute endpoints shell out to `voice-agent-control.sh` (`launchctl`, `osascript`) and **cannot work in a container** — see below. |
| `index.html` browser UI | **In-cluster** | Static asset, served from a ConfigMap so it can change without a rebuild. |
| Ollama STT/TTS (`lfm3-omni`, `phonon`) | **Out-of-cluster today** | Heavy GPU/CPU model server. Point `values.backends.sttUrl`/`ttsUrl` at an in-cluster Ollama Service or at the host. |
| OpenCode background service (tools, sessions, MCP) | **Host (or its own app)** | Owns the user's workspace and tool execution. The audio API only needs its URL; running it in-cluster is a separate decision with filesystem/tool-access implications. |
| `voice_agent.py` local mic loop (`LocalAudioTransport`) | **Host only** | Needs CoreAudio input/output devices and the per-user microphone TCC grant. Containers have no audio devices and no macOS privacy session. |
| `voice-agent-control.sh` (LaunchAgent lifecycle, mic mute via `osascript`) | **Host only** | `launchctl`/`osascript` and the user's mic are macOS-only. |
| `tts_proxy.py` | **Host only** | Works around macOS Local Network privacy for a user LaunchAgent. In-cluster this is just a normal route, so it becomes a Service/ExternalName or a configured URL instead. |
| `voice.pem` / `voice-key.pem` (mkcert TLS) | **Host only (for now)** | TLS is terminated by the shared Gateway in-cluster, so the pod speaks plain HTTP. Mount a Secret only if you want in-pod TLS. |

### The honest hard parts

- **No audio devices in a container.** The mic/speaker loop cannot be
  containerized; it is tied to macOS CoreAudio and the user's microphone
  permission. The cluster runs the network transport, not the mic.
- **The control server's lifecycle endpoints are host-only.** `control_server.py`
  reads `voice-agent-control.sh` and runs `launchctl`/`osascript`. In the
  `voice-web` pod those calls fail. The UI and audio proxying still work; the
  play/pause/stop/mute buttons do not. Making them work would need a small
  guard in `control_server.py` (e.g. `VOICE_AGENT_CONTROL=disabled`) plus a
  host-side bridge; that is a follow-up, not something this chart pretends to do.
- **WebRTC needs a reachable ICE candidate.** A pod IP is not reachable from the
  phone, and `aiortc` advertises its container address. WebRTC therefore needs
  either `hostNetwork` (so the pod binds the node's LAN address) or a TURN
  server. The **WebSocket PCM fallback** (`/ws`, proxied by `voice-web`) works
  through the Gateway with no such requirement and is the realistic in-cluster
  path.
- **`voice_web.py` imports `voice_agent`, which imports the local audio
  transport at module load.** That is why the image installs `portaudio` even
  though it never opens a device.
- **A warm session holds in-memory pipelines keyed by client id.** Both
  Deployments use `strategy: Recreate` and the audio Deployment must stay at one
  replica while state is on a `ReadWriteOnce` volume.
- **No mermaid assets were found.** The only UI asset is `index.html`; nothing in
  the voice tree produces or references a Mermaid diagram.

## Deploying

1. Build and push the image (no CI pipeline exists yet):
   `docker build -f container/Dockerfile -t ghcr.io/global-cloudwork/voice-platform:0.1.0 .`
2. Create the OpenCode service Secret out-of-band (see `examples/secret.yaml.example`).
3. Set `values.backends.*` to reachable STT/TTS and OpenCode endpoints.
4. Flip `"enabled": true` in `config.json`.
5. The shared Gateway only listens for `argocd.promotesudbury.ca` today; widen
   the listener or add one for `values.gateway.hostname` before the HTTPRoute
   will attach.

Until the cluster half is wired up, the host LaunchDaemons
(`com.global-cloudwork.voice-web`, `com.global-cloudwork.voice-agent`,
`com.global-cloudwork.tts-proxy`) remain the running system.
