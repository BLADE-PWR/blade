# ingest

The only way in for video, live or replayed. It demuxes the MPEG-TS, decodes each frame, pairs it with its telemetry
and publishes it as a JPEG. Sim truth goes on to the bus as it is. It also gives every drone its ids.

## Ids

A live drone gets its ids from the names in its telemetry: one world per mission and map, created by its first drone.

- A drone that reconnects keeps its `sid`.
- A second uplink under a name the world already has gets a suffix (`uav1-2`).
- A drone that moves to another map joins that map's world, with a new `sid`; `worlds.<wid>` lists the old one in
  `previous`, so the detector keeps its settings.
- Ids are forgotten when ingest restarts.

A replay keeps the ids it is pushed with (`/push/{sid}?wid=`) and its recorded names.

A live world ends after `EXPIRE_S` (600 s) without a frame from any of its drones, or when its mission is stopped; a
replay world ends 5 s after its last push closes. `worlds.<wid>` then carries `ended` and every service drops the
world. A drone still sending starts a new one.

## Network

| Port | Content |
|---|---|
| UDP and TCP 9000 | MPEG-TS from an uplink |
| UDP 9100 | Sim truth JSON from an uplink or a replay |
| HTTP 8001 | REST below |

## Bus

| | Subject |
|---|---|
| publishes | `frames.<sid>`: telemetry + JPEG. `ts.capture` is the grab time live; a replay adds its recording time `ts.media` |
| publishes | `truth.<sid>`, `registry.<sid>`, `events.<sid>`: sim truth |
| publishes | `raw.<sid>`: the live MPEG-TS, for the recorder |
| publishes | `worlds.<wid>`: mission, map, `kind` (live or replay), drone names by sid, `previous`, `ended` |

## REST

| Method | Path | Meaning |
|---|---|---|
| GET | `/health` | Service state |
| GET | `/streams?all=` | Streams being received; `all=true`: ended ones too |
| GET | `/worlds?mission=` | A mission's live worlds (one per map) |
| GET | `/missions` | Live missions with their worlds, for the frontend's dropdown |
| POST | `/missions/{mission}/stop` | End every world of a mission now |
| POST | `/push/{sid}?wid=` | Stream an MPEG-TS body into world `wid` (replays use this) |

Config: `VIDEO_PORT` (9000), `TRUTH_PORT` (9100), `SOURCE_IDLE_S` (3), `EXPIRE_S` (600; keep it equal to the
world's).
