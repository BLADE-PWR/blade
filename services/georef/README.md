# georef

Puts each detected box on the map: a ray from the camera through the box's anchor point, hit against the terrain of
the drone's map (`map` in the telemetry), with an uncertainty σ. It also computes the camera's ground footprint and
ground sample distance. Stateless.

## Bus

| | Subject |
|---|---|
| subscribes | `detections.<sid>` |
| publishes | `geo.<sid>`: a map point per box, the footprint, the ground sample distance, the detector model that ran |

## REST

| Method | Path | Meaning |
|---|---|---|
| GET | `/health` | Loaded maps and their extents |
| POST | `/project` | Body `{"tel", "dets", "pixels"}`: project boxes or plain pixels `[u, v]`, without the bus |

Config: `MAPS_DIR` (`maps`): every map package in it is loaded at startup.
