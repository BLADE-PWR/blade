# uplink

Runs on the Arma PC (Windows) and turns the game into a drone stream. It captures the screen, reads the frame number
from the bar in the top-left corner, pairs each frame with the telemetry the game sent for it, and sends H.264 +
telemetry as MPEG-TS to ingest. Sim truth from the game is forwarded too.

```bash
uv sync --package blade-uplink
uv run blade-uplink --drone <drone-name> --mission <mission> --server <server-ip>
```

Arma must be borderless and in the foreground, BattlEye off, and the `zpi_telemetry` extension sending to
`127.0.0.1:5005`.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--drone` | required | The drone's name, e.g. `uav1` |
| `--mission` | required | The mission's name: drones of one mission on one map share one map picture |
| `--server` | required | Ingest host |
| `--transport` | `udp` | `udp` on a wired LAN; `tcp` over the internet or Wi-Fi (resends lost packets, skips ahead to the next keyframe when more than 0.5 s behind) |
| `--fps` | 60 | Stream frame rate |
| `--bitrate` | `8M` | Must fit the PC's upload |
| `--bar-bits` | 12 | Data squares in the frame bar |
| `--bar-size` | 4 | Bar square side, screen px |

## Network

| Direction | Port | Content |
|---|---|---|
| in | UDP 5005 (localhost) | Telemetry and sim truth from the game |
| out | UDP or TCP 9000 | MPEG-TS: H.264 + one KLV telemetry packet per frame (same PTS) |
| out | UDP 9100 | Sim truth as JSON: `{"drone", "mission", "kind": "truth" \| "spawn" \| "event", "rec"}` |

## MISB ST 0601

Each KLV packet holds two items: blade's own JSON record, which the server reads, and the same telemetry as a MISB
ST 0601.8 UAS Datalink Local Set (`libs/common/blade_common/misb.py`), so standard drone video tools can show the
drone on a map. Map metres become latitude / longitude by fitting each map to the real island it is modelled on
(`ANCHORS` in `libs/common/blade_common/geo.py`); a map without an anchor gets only blade's record.

| Tag | Item | From the telemetry |
|---|---|---|
| 2 | UNIX Time Stamp | `t_capture` |
| 3, 10 | Mission ID, Platform Designation | `mission`, `drone` |
| 5, 6, 7 | Platform Heading, Pitch, Roll | 0: the camera carries the whole orientation |
| 13, 14, 15 | Sensor Latitude, Longitude, True Altitude | `camera.pos_asl` |
| 16, 17 | Sensor HFOV, VFOV | `camera.hfov_deg`, `camera.vfov_deg` |
| 18, 19, 20 | Sensor Relative Azimuth, Elevation, Roll | `camera.right/up/forward` |
| 21 | Slant Range | `laser_range_m` (when there is one) |
| 23, 24, 25 | Frame Center Latitude, Longitude, Elevation | `pos_asl + laser_range_m * forward` (when there is a range) |
| 65 | UAS LS Version Number | 8 |
| 1 | Checksum | last item |
