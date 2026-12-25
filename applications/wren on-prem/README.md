# wren

The Wren agent chat UI (sidebar + thread + composer), stored as a first-class
GitOps application instead of living loose under `~/web/chat/`.

## Layout

```
applications/wren on-prem/
├── config.json                # ApplicationSet input (enabled, namespace, versions)
├── Chart.yaml                 # authoring chart
├── values.yaml                # authoring values
├── README.md                  # this file
├── files/
│   ├── index.html             # the chat UI (mounted from a ConfigMap)
│   └── styles.css             # the UI stylesheet (mounted from a ConfigMap)
├── templates/                 # the chart
│   ├── configmap-web.yaml     # index.html + styles.css
│   ├── deployment-web.yaml    # nginx-unprivileged serving the static files
│   ├── service-web.yaml
│   └── httproute.yaml         # shared Gateway exposure
└── releases/0.1.0/            # immutable copy hydrated by the Source Hydrator
```

`releases/<version>/` is the immutable source Argo CD hydrates; the top-level
`Chart.yaml`/`values.yaml` are the authoring copy, matching the `traefik` and
`voice` convention. Bump `version` and `config.json.versions` together.

## What runs in-cluster

Wren is a static page: `index.html` links `styles.css` and contains no other
assets and no backend calls. The cluster half is therefore just a small web
server.

| Piece | Where | Why |
| --- | --- | --- |
| `index.html`, `styles.css` | **In-cluster** | Static assets, served from a ConfigMap so the page can change without rebuilding an image. |
| nginx (unprivileged, 8080) | **In-cluster** | Serves the document root as a non-root user, compatible with the hardened `securityContext`. |
| Route at `wren.promotesudbury.ca` | **In-cluster** | `HTTPRoute` on the shared Gateway, mirroring the voice app. |

## Deploying

1. `config.json` is already `"enabled": true`; the ApplicationSet picks it up
   from `main` and the Source Hydrator renders `releases/0.1.0/`.
2. The shared Gateway terminates TLS only for `argocd.promotesudbury.ca` today.
   Add a listener (and a Certificate) for `wren.promotesudbury.ca`, or reach the
   route over the plain HTTP listener, before the hostname serves HTTPS.
