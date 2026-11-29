"""Pinhole camera from Arma's tel record: pixels x right / y down, axes right / up / forward."""

from __future__ import annotations

import math

import numpy as np
from numpy.typing import ArrayLike


class Camera:
    def __init__(self, tel: dict):
        c = tel["camera"]
        self.width = float(tel["image"]["w"])
        self.height = float(tel["image"]["h"])
        self.pos = np.asarray(c["pos_asl"], dtype=np.float64)
        # re-orthonormalise: the logged axes are rounded
        forward = _unit(np.asarray(c["forward"], dtype=np.float64))
        right = np.asarray(c["right"], dtype=np.float64)
        right = _unit(right - forward * np.dot(right, forward))
        up = np.cross(right, forward)
        if np.dot(up, c["up"]) < 0:
            up = -up
        self.forward, self.right, self.up = forward, right, up
        self.tan_half_w = math.tan(math.radians(c["hfov_deg"]) / 2)
        self.tan_half_h = math.tan(math.radians(c["vfov_deg"]) / 2)
        self.laser_range_m = tel.get("laser_range_m")

    def rays(self, px: ArrayLike, py: ArrayLike) -> np.ndarray:
        """Returns the unit direction (n, 3) of the ray through each pixel (px, py)."""
        px = np.atleast_1d(np.asarray(px, dtype=np.float64))
        py = np.atleast_1d(np.asarray(py, dtype=np.float64))
        a = (2 * px / self.width - 1) * self.tan_half_w
        b = (1 - 2 * py / self.height) * self.tan_half_h
        d = self.forward[None, :] + a[:, None] * self.right[None, :] + b[:, None] * self.up[None, :]
        return d / np.linalg.norm(d, axis=1, keepdims=True)

    def project(self, pts: ArrayLike) -> np.ndarray:
        """Returns the pixel (n, 2) of each map point (n, 3); NaN for points behind the camera."""
        p = np.atleast_2d(np.asarray(pts, dtype=np.float64)) - self.pos
        depth = p @ self.forward
        out = np.full((len(p), 2), np.nan)
        ok = depth > 0.1
        out[ok, 0] = (0.5 + (p[ok] @ self.right) / (depth[ok] * 2 * self.tan_half_w)) * self.width
        out[ok, 1] = (0.5 - (p[ok] @ self.up) / (depth[ok] * 2 * self.tan_half_h)) * self.height
        return out

    def ifov_rad(self) -> float:
        """Returns the angle one pixel covers at the image centre."""
        return 2 * self.tan_half_w / self.width


def _unit(v: np.ndarray) -> np.ndarray:
    return v / np.linalg.norm(v)
