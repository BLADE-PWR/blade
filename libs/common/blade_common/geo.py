"""Map positions as WGS84 latitude / longitude. A map position is metres east / north of the map's south-west
corner. The game maps are not true copies of the real islands (other size, slightly turned), so each map is fitted
to its island by two reference points: places seen both in the game and on a real map, far apart."""

from __future__ import annotations

import math

# per map: two places as ((x, y) in the game, m), ((latitude, longitude) on a real map, deg)
REFERENCE_POINTS = {
    "altis": (((2310.08, 9201.43), (39.829543, 25.044519)), ((28530.7, 25722.3), (40.034230, 25.449009))),
    "stratis": (((2603.88, 315.867), (39.462082, 24.986061)), ((6774.7, 5333.1), (39.530887, 25.056792))),
}

WGS84_A = 6378137.0  # semi-major axis, m
WGS84_E2 = (1 / 298.257223563) * (2 - 1 / 298.257223563)  # first eccentricity squared


def _metres_per_radian(lat: float) -> tuple[float, float]:
    """Returns how many metres one radian is at this latitude: (north-south, east-west)."""
    s = math.sin(math.radians(lat))
    w = 1 - WGS84_E2 * s * s
    return WGS84_A * (1 - WGS84_E2) / w**1.5, WGS84_A / math.sqrt(w) * math.cos(math.radians(lat))


def to_latlon(map_name: str, x: float, y: float) -> tuple[float, float]:
    """Converts a position on a map (metres east / north of its south-west corner) to (latitude, longitude) deg."""
    ((x1, y1), (lat1, lon1)), ((x2, y2), (lat2, lon2)) = REFERENCE_POINTS[map_name]
    north, east = _metres_per_radian(lat1)
    # points as complex numbers (east + i*north): one multiplication by `turn` scales and turns game metres
    # into real metres around the first point
    turn = complex(math.radians(lon2 - lon1) * east, math.radians(lat2 - lat1) * north) / complex(x2 - x1, y2 - y1)
    real = turn * complex(x - x1, y - y1)
    return lat1 + math.degrees(real.imag / north), lon1 + math.degrees(real.real / east)
