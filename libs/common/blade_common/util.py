"""Small helpers shared by the services: grouping nearby objects, point in polygon, zip extraction."""

from __future__ import annotations

import math
import shutil
import zipfile
from collections.abc import Sequence
from pathlib import Path


def near_groups(objs: list[dict], radius_m: float) -> list[list[dict]]:
    """Splits objects (dicts with "oid" and "xy") into groups where each object is within radius_m of another one
    in its group, directly or through others. Returns the groups; a lone object is a group of one."""
    seen: set[str] = set()
    groups = []
    for o in objs:
        if o["oid"] in seen:
            continue
        group, todo = [], [o]
        seen.add(o["oid"])
        while todo:
            a = todo.pop()
            group.append(a)
            for b in objs:
                if b["oid"] not in seen and math.dist(a["xy"], b["xy"]) <= radius_m:
                    seen.add(b["oid"])
                    todo.append(b)
        groups.append(group)
    return groups


def inside(poly: Sequence[Sequence[float]], x: float, y: float) -> bool:
    """Returns whether the point (x, y) is inside the polygon [[x, y], ...] (ray casting)."""
    hit = False
    for (x1, y1), (x2, y2) in zip(poly, [*poly[1:], poly[0]]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1 + 1e-12) + x1:
            hit = not hit
    return hit


def find_in_zip(zf: zipfile.ZipFile, filename: str) -> str | None:
    """Finds the first entry whose path ends with `filename` (e.g. "model.yaml") and returns the folder it is in,
    like "yolo_small/", or "" when it is at the top level. Returns None when no entry matches."""
    hit = next((n for n in zf.namelist() if n.endswith(filename)), None)
    return None if hit is None else hit[: -len(filename)]


def extract_folder(zf: zipfile.ZipFile, prefix: str, dest: Path) -> None:
    """Extracts every file under the folder `prefix` of the zip into dest, leaving out paths that would land
    outside dest."""
    for n in zf.namelist():
        if n.startswith(prefix) and not n.endswith("/") and ".." not in n:
            target = dest / n[len(prefix) :]
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(n) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
