"""Force groups: objects close to each other, whatever their class, for the operator's map. Not alerts: no
rule, no severity. Same single-linkage grouping as the vehicle_group rule."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from blade_common.contracts import Vec2
from blade_common.util import near_groups

PAD_M = 20.0  # m, the outline reaches this far around the outermost objects (so one object has an area too)
PAD_POINTS = 12


@dataclass
class Params:
    radius_m: float = 150.0
    min_count: int = 2
    max_age_s: float = 60.0  # stale objects count as long as this since they were last seen


def mean_vel(vels: list[Vec2]) -> Vec2 | None:
    """Returns the mean of the velocities, or None without any."""
    return (sum(v[0] for v in vels) / len(vels), sum(v[1] for v in vels) / len(vels)) if vels else None


def same_group(a: set[str], b: set[str]) -> bool:
    """Returns whether two groups of oids are the same group whose members changed a little: at least half of the
    larger one is shared."""
    return len(a & b) * 2 >= max(len(a), len(b))


def convex_hull(pts: list[Vec2]) -> list[Vec2]:
    """Returns the convex hull of the points, counter-clockwise (Andrew's monotone chain)."""
    pts = sorted(set(pts))
    if len(pts) < 3:
        return pts

    def half(points: list[Vec2]) -> list[Vec2]:
        out: list[Vec2] = []
        for p in points:
            while (
                len(out) >= 2
                and (out[-1][0] - out[-2][0]) * (p[1] - out[-2][1]) - (out[-1][1] - out[-2][1]) * (p[0] - out[-2][0])
                <= 0
            ):
                out.pop()
            out.append(p)
        return out[:-1]

    return half(pts) + half(pts[::-1])


def area(poly: list[Vec2]) -> float:
    """Returns the area of a polygon, m2."""
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(poly, poly[1:] + poly[:1]))) / 2


def outline(xys: list[Vec2]) -> list[Vec2]:
    """Returns the outline around the points: their hull, padded by PAD_M all round."""
    ring = [
        (PAD_M * math.cos(2 * math.pi * k / PAD_POINTS), PAD_M * math.sin(2 * math.pi * k / PAD_POINTS))
        for k in range(PAD_POINTS)
    ]
    return convex_hull([(x + dx, y + dy) for x, y in xys for dx, dy in ring])


def describe(cid: str, members: list[dict]) -> dict:
    """Returns a force group as published in clusters.<wid>: members, composition, centre, outline, area, motion."""
    xys = [tuple(o["xy"]) for o in members]
    hull = outline(xys)
    comp: dict[str, int] = {}
    for o in members:
        comp[o["grp"]] = comp.get(o["grp"], 0) + 1
    vel = mean_vel([o["vel"] for o in members if o.get("vel") and o["state"] == "active"])  # a stale one is frozen
    return {
        "cid": cid,
        "objects": sorted(o["oid"] for o in members),
        "composition": comp,
        "centre": (round(sum(x for x, _ in xys) / len(xys), 1), round(sum(y for _, y in xys) / len(xys), 1)),
        "hull": [(round(x, 1), round(y, 1)) for x, y in hull],
        "area_m2": round(area(hull)),
        "vel": None if vel is None else (round(vel[0], 2), round(vel[1], 2)),
    }


@dataclass
class Grouper:
    """Finds the force groups, keeping a group's id while its members change a little."""

    params: Params = field(default_factory=Params)
    prev: dict[str, set[str]] = field(default_factory=dict)  # cid -> members at the last update
    made: int = 0  # group ids given so far

    def update(self, objects: dict[str, dict], t: float) -> list[dict]:
        """Returns the force groups among the objects at world time t, biggest first."""
        p = self.params
        near = [o for o in objects.values() if o.get("state") == "active" or t - o["last"] <= p.max_age_s]
        groups = [g for g in near_groups(near, p.radius_m) if len(g) >= p.min_count]
        free = dict(self.prev)
        out, now = [], {}
        for g in sorted(groups, key=len, reverse=True):
            ids = {o["oid"] for o in g}
            best = max(
                (c for c, m in free.items() if same_group(ids, m)), key=lambda c: len(ids & free[c]), default=None
            )
            if best is None:
                self.made += 1
            cid = best if best is not None else f"g-{self.made:04d}"
            free.pop(cid, None)
            now[cid] = ids
            out.append(describe(cid, g))
        self.prev = now
        return out
