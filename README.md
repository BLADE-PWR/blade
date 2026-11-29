# blade

Server side of a drone ISR system built on Arma 3. An Arma PC plays the drone: it sends one MPEG-TS
stream (H.264 + one telemetry packet per frame). The server detects objects in the video, places them
on the map, fuses the drones of one mission into one world picture and raises attention cues for the operator.

Services talk over NATS, keyed by stream id (`sid`) and frame. REST is for control and for reading what is there
when a client starts; every change after that travels on the bus.

Ids used everywhere in the code:

| Id | What it names | Example |
|---|---|---|
| `sid` | one drone's stream; ingest picks it (sessions, for a replay) | `d-3627ef` |
| `wid` | a world: the shared picture of one mission on one map | `w-fe02ab` |
| `oid` | an object in a world, after fusion | `w-0017` |
| `tid` | a track: one object followed by the detector in one stream | `12` |
| `eid`, `aid`, `cid` | a world event, an alert, a force group (cluster) | |

![Architecture](docs/architecture.png)

## Services

Each service has its own README with its API.

| Service | Port | What it does |
|---|---|---|
| [uplink](services/uplink/README.md) | (Arma PC) | Captures the game screen, pairs each frame with telemetry, sends MPEG-TS |
| [ingest](services/ingest/README.md) | 8001, 9000, 9100/udp | Receives video and sim truth, publishes decoded frames |
| [sessions](services/sessions/README.md) | 8002 | Records live missions, imports recordings, replays them |
| [detector](services/detector/README.md) | 8003 | YOLO (ONNX Runtime) + BoT-SORT tracking per stream |
| [georef](services/georef/README.md) | 8004 | Projects each box onto the terrain |
| [world](services/world/README.md) | 8005 | Fuses per-stream tracks into map objects |
| [terrain](services/terrain/README.md) | 8006 | Serves map packages: metadata, heights, image crops |
| [evaluator](services/evaluator/README.md) | 8007 | Measures position error against sim truth |
| [decision](services/decision/README.md) | 8008 | Rules that raise alerts for the operator |
| [gateway](services/gateway/README.md) | 8000 | The one entry point for clients: sessions, `/api` proxy, WebSocket |

## Bus subjects

Every message is one envelope (`sid`, `frame`, `wid`, `ts`, `data`). Payload schemas are in
`contracts/`, generated from `libs/common/blade_common/contracts.py`; the frontend's types are generated from them.
After changing a contract: `uv run python -m blade_common.contracts`, then `npm run contracts` in `frontend/`.

| Subject | From | Payload |
|---|---|---|
| `frames.<sid>` | ingest | telemetry + JPEG |
| `truth.<sid>`, `registry.<sid>`, `events.<sid>` | ingest | sim truth from the game |
| `raw.<sid>` | ingest | live MPEG-TS bytes, for recording |
| `detections.<sid>` | detector | boxes with class, track id, confidence |
| `geo.<sid>` | georef | map position and σ per box, camera footprint |
| `world.<wid>.objects`, `world.<wid>.events` | world | fused objects, events (explosions) |
| `alerts.<wid>` | decision | active alerts |
| `eval.<wid>` | evaluator | CEP and detection rate |
| `worlds.<wid>` | ingest | a world started, a drone joined it, or it ended: its mission, map and drone names |
| `diag.<service>` | all | per-stream fps, latency, drops |

## Frontend

[frontend](frontend/README.md) is a React + TypeScript app (Vite) that talks only to the gateway: REST for control, the
WebSocket for live data. In dev, Vite forwards `/api`, `/sessions`, `/detectors`, `/streams` and `/ws` to
the gateway on `127.0.0.1:8000` (`GATEWAY_URL` for another machine). Its top bar switches between Live (a dropdown of
the running missions) and Replay (a dropdown of the recordings); below are the drones' video with boxes and the map.
How to draw object motion (arrows, prediction cones): `services/world/README.md`.

## Clone

Map packages (`maps/`), model weights (`*.onnx`) and the example recording are stored with
[Git LFS](https://git-lfs.com) (~740 MB). Install it once per machine before cloning (`brew install git-lfs` on
macOS; Git for Windows already includes it):

```bash
git lfs install
git clone https://github.com/BLADE-PWR/blade.git
```

If the repo was cloned before Git LFS was installed, files in `maps/` and `models/` are small text pointers instead of
the real data. To download them, run inside the repo:

```bash
git lfs install && git lfs pull
```

Optional: make `git blame` skip the commits that only reformatted code (GitHub does this on its own):
```bash
git config blame.ignoreRevsFile .git-blame-ignore-revs
```

## Run

Needs a map package in `maps/<map name>` (altis and stratis are included) and, for replays, a recording in
`recordings/` (one example is included; new recordings are git-ignored).

```bash
uv sync
```

```bash
brew install nats-server
```

```bash
uv run python tools/dev.py
```

`tools/dev.py` starts NATS and every service in one terminal. Detectors run in `auto` mode by default: each frame goes to
the model whose size range covers the scene (zoom and range decide it; see `services/detector/README.md`, "Auto model"),
and nothing is detected where none does. Pick one model for all streams with `--model <model name>` (see `models/`).

Watch in the browser (Node.js 22+): start the frontend, open http://localhost:5173 and pick a live mission or a
recording to replay:
```bash
cd frontend && npm install && npm run dev
```

On the Arma PC (Windows), see [uplink](services/uplink/README.md):
```bash
uv run blade-uplink --drone <drone-name> --mission <mission> --server <server-ip>
```

With Docker:
```bash
docker compose -f deploy/compose.yaml up --build
```

Tests:
```bash
uv run pytest
```

Every check (ruff lint and format, pyright, the tests, and in `frontend/` the TypeScript check, Biome lint and
format and the build), with a pass / fail summary at the end:
```bash
uv run python tools/check.py
```
Formatting is automatic: `uv run ruff format .` for Python, `npm run format` in `frontend/` for TypeScript.

## Map package

To support a new map, export it with grad_meh in the game, then run these commands to build a map package in
`maps/<map name>`:

```bash
uv run python terrain/build_dem.py "<Arma 3 path>/grad_meh/<map name>" --out maps/<map name>
```

```bash
uv run python terrain/build_ortho.py "<Arma 3 path>/grad_meh/<map name>" --out maps/<map name>
```

`<map name>` must match the name the Arma's `worldName` in lower case (e.g., `altis`, `stratis`).

## Repository

```
contracts/   JSON Schema per bus subject (generated)
libs/        common (envelope, NATS helpers, KLV), geometry (camera, terrain, sigma), frame_code, enhance
services/    one folder per service, each with a README
frontend/    operator web app (React + TypeScript, Vite); not part of the uv workspace
tools/       check.py, dev.py, busmon.py, eval_report.py, pixel_error.py, world_score.py
models/      model packages (weights in Git LFS)
maps/        map packages: altis, stratis (Git LFS)
recordings/  one example recording (Git LFS); others are git-ignored
terrain/     map package builders
deploy/      Dockerfile, compose.yaml, compose.gpu.yaml, nats.conf
docs/        architecture.mmd (Mermaid source) and the rendered architecture.png
tests/       unit/integration tests
```
