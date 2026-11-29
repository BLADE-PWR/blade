# blade

Server side of a drone reconnaissance system built on Arma 3. Each Arma PC plays one drone and streams its screen
with telemetry. The server finds objects in the video, places them on the map, merges what every drone of a mission
sees into one picture, and points the operator at what is worth a look. A React app shows it all.

![Architecture](docs/architecture.png)

## Quick start

Needs [uv](https://docs.astral.sh/uv/), [Git LFS](https://git-lfs.com), `nats-server` (macOS:
`brew install nats-server`) and Node.js 22+. Maps, models and the example recording are in Git LFS (~740 MB).

```bash
git lfs install
git clone https://github.com/BLADE-PWR/blade.git
cd blade
uv sync
uv run python tools/dev.py
```

`tools/dev.py` starts NATS and every service in one terminal; Ctrl+C stops them all. Without an NVIDIA GPU add
`--detect-fps 5`; `--help` lists the rest. Then, in a second terminal:

```bash
cd frontend
npm install
npm run dev
```

Open http://localhost:5173 and pick the example recording under Replay. To fly a drone live, run the
[uplink](services/uplink/README.md) on the Arma PC:

```bash
uv run blade-uplink --drone <drone-name> --mission <mission> --server <server-ip>
```

With Docker instead: `docker compose -f deploy/compose.yaml up --build` (add `-f deploy/compose.gpu.yaml` for an
NVIDIA GPU).

If you cloned before installing Git LFS, `maps/` and `models/` hold small pointer files: run
`git lfs install && git lfs pull`.

## Services

They talk over NATS. REST is for control and for what a client reads when it starts; every change after that travels
on the bus. Each service's README lists its API.

| Service | Port | What it does |
|---|---|---|
| [uplink](services/uplink/README.md) | (Arma PC) | Captures the game, pairs each frame with its telemetry, sends MPEG-TS |
| [ingest](services/ingest/README.md) | 8001, 9000, 9100/udp | Receives video and sim truth, publishes decoded frames, gives drones their ids |
| [sessions](services/sessions/README.md) | 8002 | Records live missions and replays them |
| [detector](services/detector/README.md) | 8003 | YOLO detection and tracking per stream |
| [georef](services/georef/README.md) | 8004 | Puts each box on the terrain |
| [world](services/world/README.md) | 8005 | Fuses the drones' tracks into map objects |
| [terrain](services/terrain/README.md) | 8006 | Map packages: heights and background images |
| [evaluator](services/evaluator/README.md) | 8007 | Scores the pipeline against the game's sim truth |
| [decision](services/decision/README.md) | 8008 | Alerts and force groups for the operator |
| [gateway](services/gateway/README.md) | 8000 | The one entry point for the frontend: sessions, `/api` proxy, WebSocket |
| [frontend](frontend/README.md) | 5173 (dev) | The operator app |

## Ids

| Id | Names | Example |
|---|---|---|
| `sid` | one drone's stream | `d-3627ef` |
| `wid` | a world: one mission on one map | `w-fe02ab` |
| `oid` | an object in a world | `w-0017` |
| `tid` | a track: one object followed in one stream | `12` |
| `eid`, `aid`, `cid` | an event, an alert, a force group | |

People pick the names (`--drone`, `--mission`); the server picks the ids.

## Bus

Every message is one envelope: `sid`, `frame`, `wid`, `ts` (timestamps per stage) and `data`. The payload of each
subject is defined in `libs/common/blade_common/contracts.py`; `contracts/` holds the JSON schemas generated from it,
and the frontend's types are generated from those.

| Subject | From | Payload |
|---|---|---|
| `frames.<sid>` | ingest | telemetry + JPEG |
| `truth.<sid>`, `registry.<sid>`, `events.<sid>` | ingest | sim truth: unit positions, spawns, events |
| `raw.<sid>` | ingest | the live MPEG-TS, for recording |
| `worlds.<wid>` | ingest | a world started, a drone joined it, or it ended |
| `detections.<sid>` | detector | boxes with class, track id, confidence |
| `geo.<sid>` | georef | a map position and σ per box, the camera footprint |
| `world.<wid>.objects`, `world.<wid>.events` | world | fused objects, events (explosions) |
| `alerts.<wid>`, `clusters.<wid>` | decision | alerts, force groups |
| `eval.<wid>` | evaluator | accuracy against sim truth |
| `diag.<service>` | all | fps, latency and drops per stream |

## Development

```bash
uv run python tools/check.py
```

Runs every check (ruff, ruff format, pyright, pytest, and in `frontend/` the generated types, tsc, Biome and the
build) and prints a pass / fail summary. To format: `uv run ruff format .`, and `npm run format` in `frontend/`.

After changing a contract: `uv run python -m blade_common.contracts`, then `npm run contracts` in `frontend/`.

To make `git blame` skip the formatting-only commits (GitHub does it on its own):
`git config blame.ignoreRevsFile .git-blame-ignore-revs`.

Other tools, each with `--help`:

| Tool | What it does |
|---|---|
| `tools/busmon.py` | Watch the bus: rate, size and newest message per subject |
| `tools/eval_report.py` | Tables from the evaluator's CSVs |
| `tools/world_score.py` | How well the world model keeps one id per real object, offline against sim truth |
| `tools/pixel_error.py` | Detector box error in pixels against sim truth, for one recording segment |

## Map package

A map package is `maps/<map>/`, where `<map>` is Arma's `worldName` in lower case (`altis`, `stratis`). To add a map,
export it with grad_meh in the game, then:

```bash
uv run python terrain/build_dem.py "<Arma 3 path>/grad_meh/<map>" --out maps/<map>
uv run python terrain/build_ortho.py "<Arma 3 path>/grad_meh/<map>" --out maps/<map>
```

## Repository

```
services/    one folder per service, each with a README
libs/        common (contracts, bus, KLV, MISB), geometry (camera, terrain), frame_code, enhance
frontend/    the operator app (React + TypeScript); not part of the uv workspace
contracts/   JSON schema per bus subject (generated)
tools/       dev.py, check.py and the tools above
terrain/     map package builders
maps/        map packages (Git LFS)
models/      detector model packages (Git LFS)
recordings/  one example recording (Git LFS); new ones are git-ignored
deploy/      Dockerfile, compose files, nats.conf
docs/        the architecture diagram (architecture.mmd is its source)
tests/       tests
```
