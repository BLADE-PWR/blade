# gateway

The one entry point for the frontend: replay sessions, a proxy to the other services' REST APIs, and one WebSocket
with the live data.

Live drones need no session: a client watches a mission. A replay needs a session, kept in memory only. When its last
viewer leaves, its replays pause; after `SESSION_IDLE_S` (30 s) with no viewer it is deleted, so closing the tab
ends the replay.

## REST

| Method | Path | Meaning |
|---|---|---|
| GET | `/health` | NATS state and service URLs |
| POST | `/sessions` | Create a session (body below) |
| GET | `/sessions`, `/sessions/{id}` | List sessions, one session |
| POST | `/sessions/{id}/start` | Assign the streams to detector replicas, start the replays |
| POST | `/sessions/{id}/stop` | Stop the replays |
| DELETE | `/sessions/{id}` | Stop the replays and delete the session |
| PATCH | `/sessions/{id}/replays/{wid}` | Replay control: any of `paused`, `speed`, `seek_s`, `step`, `loop` |
| GET | `/detectors` | Live detector replicas and stream assignments |
| GET | `/streams` | Streams ingest is receiving |

Session body: each replay plays every drone of one recording into a world of its own, under new stream ids.

```json
{"name": "session", "model": null,
 "replays": [{"recording": "<id>", "wid": "rw-1", "sids": {"uav1": "rp-1", "uav2": "rp-2"},
              "speed": 1.0, "loop": false, "offset_s": 0}]}
```

## Proxy

`/api/<area>/...` goes to a service (see its README for the paths). A service that does not answer within 30 s gives
`504 <service> is not answering`; one that is not running gives `502 <service> is not running`.

| Prefix | Service | Path there |
|---|---|---|
| `/api/models` | detector | `/models` |
| `/api/detector` | detector | `/streams` |
| `/api/routing` | detector | `/routing` |
| `/api/missions` | ingest | `/missions` |
| `/api/recordings` | sessions | `/recordings` |
| `/api/replays` | sessions | `/replays` |
| `/api/maps` | terrain | `/maps` |
| `/api/worlds` | world | `/worlds` |
| `/api/decision` | decision | `/worlds` |
| `/api/eval` | evaluator | `/worlds` |

## WebSocket

`/ws?session=<id>` sends a session's worlds; `/ws?mission=<name>` sends every live world of a mission (one per map),
including ones that start later. The server only sends. A slow client loses messages instead of slowing the bus.

Text messages are JSON `{"type", "sid", "wid", "frame", "ts", "data"}`:

| `type` | Content |
|---|---|
| `session` | The session, once at the start (`?session=` only) |
| `world` | A world's mission, map and drone names: at the start, when a drone joins, and with `ended` at the end |
| `snapshot` | Every current object of a world, once at the start |
| `detections`, `geo` | One frame's boxes and map points |
| `world.objects`, `world.events` | Changed objects, events |
| `alerts`, `clusters` | Active alerts, force groups |
| `eval` | Accuracy against sim truth |
| `diag` | Per-service fps, latency and drops |

Binary messages are video previews: `"ZPIF"` + header length (uint32, big-endian) + header JSON
(`{"type": "frame", "sid", "drone", "frame", "w", "h", "src"}`) + JPEG, at most `PREVIEW_FPS` per drone and
`PREVIEW_W` wide.

Config: `PREVIEW_FPS` (15), `PREVIEW_W` (960), `SESSION_IDLE_S` (30), and `<SERVICE>_URL` for each service.
