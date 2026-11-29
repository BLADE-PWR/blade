"""Box size on the ground from the frame's telemetry: drop boxes no object of their group can fill (model.yaml
max_size_m), and pick the model input size that brings small objects to the size the model knows (auto_imgsz)."""

from __future__ import annotations

import math

import numpy as np

from blade_geometry import Camera

PAD_PX = 3.0  # boxes of tiny objects come out a few px bigger than the object
STRONG_CONF = 0.5  # boxes this sure judge whether the frame's scale is right
MIN_STRONG = 3


def metres_per_px(tel: dict, xyxy: np.ndarray) -> np.ndarray:
    """Returns the metres per tel image pixel at each box: the centre pixel's angle times the depth, along the optical
    axis, of where the box's bottom centre meets flat ground through the laser point. NaN without a laser range or
    above the horizon."""
    rng = tel.get("laser_range_m") or 0.0
    if not rng > 0 or not len(xyxy):
        return np.full(len(xyxy), np.nan)
    cam = Camera(tel)
    d = cam.rays((xyxy[:, 0] + xyxy[:, 2]) / 2, xyxy[:, 3])
    with np.errstate(divide="ignore", invalid="ignore"):
        t = rng * cam.forward[2] / d[:, 2]
    t = np.where(t > 0, np.minimum(t, 2 * rng), np.nan)  # cap: hills break the flat ground far off
    return cam.ifov_rad() * t * (d @ cam.forward)


def too_big(
    max_m: np.ndarray, tel: dict, xyxy: np.ndarray, conf: np.ndarray, cls: np.ndarray, sx: float, sy: float
) -> np.ndarray:
    """Returns a mask of the boxes (decoded image pixels, scaled by sx, sy to tel pixels) whose longer side is longer
    on the ground than max_m[cls]. When most confident boxes of the frame look too big, the telemetry is wrong
    (another scene, zoom lag), not the boxes, so the frame keeps them all."""
    if not len(xyxy) or np.isinf(max_m).all():
        return np.zeros(len(xyxy), bool)
    b = xyxy * np.array([sx, sy, sx, sy])
    side = np.maximum(b[:, 2] - b[:, 0], b[:, 3] - b[:, 1])
    with np.errstate(invalid="ignore"):
        big = side > max_m[cls] / metres_per_px(tel, b) + PAD_PX
    strong = (conf >= STRONG_CONF) & np.isfinite(max_m[cls])
    if strong.sum() >= MIN_STRONG and big[strong].mean() > 0.5:
        return np.zeros(len(xyxy), bool)
    return big


def px_on_target(tel: dict, object_m: float, imgsz: int, img_w: int, img_h: int) -> float:
    """Returns the pixels an object of object_m metres at the laser point takes at a model input of imgsz (the frame's
    longer side scaled to it). NaN without a laser range. Depends on the zoom (hfov) and the range, not on the stream's
    resolution, which the model's input size replaces."""
    rng = tel.get("laser_range_m") or 0.0
    if not rng > 0:
        return math.nan
    px_per_m = img_w / tel["image"]["w"] / (Camera(tel).ifov_rad() * rng)  # decoded image px per metre
    return object_m * px_per_m * imgsz / max(img_w, img_h)


def auto_imgsz(base: int, auto: dict, tel: dict, img_w: int, img_h: int) -> int:
    """Returns the model input size (a multiple of 128, base..auto["max"]) at which an object of auto["object_m"]
    metres at the laser point is auto["min_px"] px; base without a laser range."""
    unit = px_on_target(tel, auto["object_m"], 1, img_w, img_h) if auto else math.nan
    if not unit > 0:
        return base
    return int(min(max(base, 128 * math.ceil(auto["min_px"] / unit / 128)), auto["max"]))
