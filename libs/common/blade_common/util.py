from __future__ import annotations

import math
import shutil
import zipfile
from collections.abc import Sequence
from pathlib import Path


def near_groups(objs: list[dict], radius_m: float) -> list[list[dict]]:
    """Groups objects within radius_m of each other, directly or through others."""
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
    hit = False
    for (x1, y1), (x2, y2) in zip(poly, [*poly[1:], poly[0]]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1 + 1e-12) + x1:
            hit = not hit
    return hit


def find_in_zip(zf: zipfile.ZipFile, filename: str) -> str | None:
    """Folder in the zip that holds filename ("" at the top level), or None."""
    hit = next((n for n in zf.namelist() if n.endswith(filename)), None)
    return None if hit is None else hit[: -len(filename)]


def extract_folder(zf: zipfile.ZipFile, prefix: str, dest: Path) -> None:
    """Skips paths that would land outside dest."""
    for n in zf.namelist():
        if n.startswith(prefix) and not n.endswith("/") and ".." not in n:
            target = dest / n[len(prefix) :]
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(n) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
