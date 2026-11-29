# world

Builds the map picture: fuses the per-stream points into objects with stable ids (one Kalman filter each) and merges
the same object seen by several drones of a world. An object is published after `CONFIRM_N` observations, turns
`stale` after `STALE_S` unseen, and expires after `EXPIRE_S`.

A stale object is `hidden` once a working camera has watched its spot for 3 s without finding it ("working": its
detector runs a model, not `none`). Otherwise it is only out of view.

A moving object also carries `pred`: straight-line positions 30 s and 60 s after `last`, each with a 1-σ radius that
grows with time.

A world stays on one map: every map's coordinates start at 0, 0, so they cannot be fused.

## Time

Each world runs on its own clock (`clock.py`); `first`, `last`, and event and alert times are on it. Every
`world.<wid>.objects` carries it as `t`, and it is published once a second while it moves.

- **Live:** the wall clock.
- **Replay:** the recording time (`ts.media`). A paused replay stands still (nothing goes stale), ×2 runs twice as
  fast, a seek ahead is time passing.
- **A replay going back** (seek back, loop): everything the world saw is dropped and listed in `forgotten`, and the
  replay carries on from the world's current time.
- **Live and replay in one world:** the wall clock, for all of them.

## Drawing motion

For a map client (the frontend does this in `frontend/src/MapView.tsx`):

- Draw an arrow and a cone only for objects with `pred`; the others stand still within the noise.
- Arrow: from `xy` to `xy + vel * N s` (the frontend uses 10 s), so length scales with speed the same for every class.
- Cone: the hull of circles of radius `k * sigma_m` around `xy` and each `pred[].xy`. k = 2 holds the object ~86 % of
  the time; k = 1 only ~39 %, which looks more certain than it is.
- Hide a horizon once `last + dt_s` is behind the world's `t` (not the client's clock: a paused replay keeps its
  predictions).

## Bus

| | Subject |
|---|---|
| subscribes | `geo.<sid>` |
| subscribes | `worlds.<wid>`: an ended world is dropped |
| publishes | `world.<wid>.objects`: changed objects, `expired` and `forgotten` ids, counts per group, the clock `t` |
| publishes | `world.<wid>.events`: events such as explosions |

## REST

| Method | Path | Meaning |
|---|---|---|
| GET | `/health` | Objects per world |
| GET | `/worlds` | Worlds |
| GET | `/worlds/{wid}/snapshot` | Every current object and event of a world |
| GET | `/worlds/{wid}/objects/{oid}` | One object with its position history |
| GET | `/worlds/{wid}/export?format=geojson\|kml` | The world now as GeoJSON or KML, at latitude / longitude |

Config: `CONFIRM_N` (5), `STALE_S` (3), `EXPIRE_S` (600), `EVENT_TTL_S` (5), `EVENT_CLASSES` (`explosion,tank_fire`).
