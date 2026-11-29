# sessions

Records live missions and replays them. A replay pushes every drone of a recording back into ingest under new stream
ids, so from there on it looks live, except that its frames carry their recording time. The world runs the replay on
that time, so a pause does not age the world and other speeds keep the objects' speeds right.

All drones of a replay share one clock (`clock.py`): pause, speed, seek, step and loop move them together, and a
drone that joined the mission late joins the replay at the same moment.

## Recordings

Each live world is recorded as `recordings/<time>_<mission>_<map>/` (local time):

```
manifest.json   mission, map, start, end, and each drone's segments
uav1/000/       one segment: stream.ts (the MPEG-TS as it arrived), index.jsonl, truth.jsonl, manifest.json
uav1/001/       uav1 reconnected: a new MPEG-TS stream
uav2/000/
```

A reconnect starts a new segment, and each segment is replayed separately, because two MPEG-TS streams in a row would
pair frames with the wrong telemetry. A recording is finished when ingest ends its world; until then it is listed with
`recording: true` and cannot be replayed.

An imported stream (a zip, a folder on the server, or the dataset generator's stills) becomes a one-drone recording:

```bash
uv run blade-import-stills <dataset> --split val --map <map> --out recordings/stills_val
```

## Bus

| | Subject |
|---|---|
| subscribes | `raw.<sid>`: video to record |
| subscribes | `truth.<sid>`, `registry.<sid>`, `events.<sid>`: sim truth to record |
| subscribes | `worlds.<wid>`: an ended world's recording is finished |

## REST

| Method | Path | Meaning |
|---|---|---|
| GET | `/health` | Service state |
| GET | `/recordings`, `/recordings/{id}` | List recordings, one recording's manifest |
| POST | `/recordings?name=` | Upload a recording as a zip (with `stream.ts`) |
| POST | `/recordings/register` | Body `{"path", "name"}`: use a folder on the server as a recording |
| GET | `/recording/active` | What is being recorded now |
| PUT | `/recording/{sid}` | Body `{"on": bool}`: record a stream or not |
| POST | `/replays` | Start a replay (body below); 409 while the recording is still being written |
| GET | `/replays` | Replays: state, position, speed, drones and their segments on the timeline |
| PATCH | `/replays/{wid}` | Any of `paused`, `speed`, `seek_s`, `step` (pause and send N frames), `loop` |
| DELETE | `/replays/{wid}` | Stop a replay |

Replay body:

| Field | Default | Meaning |
|---|---|---|
| `recording` | required | Recording id |
| `wid` | required | The world it plays into; one replay per world |
| `sids` | required | Drone name in the recording → the stream id it plays under |
| `speed` | 1.0 | Playback speed |
| `loop` | false | Start over at the end; otherwise pause there |
| `offset_s` | 0 | Start position |
| `truth` | true | Replay the sim truth too |

Config: `RECORDINGS_DIR` (`recordings`), `RECORD_ALL` (1), `RECORD_IDLE_S` (660: a recording whose world never ended
is finished after this long without data), `INGEST_URL`, `INGEST_TRUTH_HOST`, `INGEST_TRUTH_PORT`.
