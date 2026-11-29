# terrain

Serves map packages (`maps/<id>/` with `meta.json`, `dem.tif` and `ortho/`): terrain heights and north-up images for
the map background. Does not use the bus.

## REST

| Method | Path | Meaning |
|---|---|---|
| GET | `/health` | Available maps |
| GET | `/maps` | Map packages |
| GET | `/maps/{id}/meta` | Extent, height range, orthophoto levels |
| GET | `/maps/{id}/height?x=&y=` | Terrain height at a map position |
| GET | `/maps/{id}/crop?x0=&y0=&x1=&y1=&mpp=&layer=` | PNG of an area at `mpp` metres per pixel (at most 2048 px a side) |

`layer`: `auto` (the orthophoto where there is one, else hillshade), `ortho` or `hillshade`. The headers `X-Layer`
and `X-Extent` say what was used.

Config: `MAPS_DIR` (`maps`).
