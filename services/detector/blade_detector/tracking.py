"""One BoT-SORT per stream, fed with ONNX detections (it needs the image for camera-motion compensation)."""

from __future__ import annotations

import numpy as np


class Dets:
    """Boxes in the form BOTSORT.update expects."""

    def __init__(self, xyxy: np.ndarray, conf: np.ndarray, cls: np.ndarray):
        self.xyxy, self.conf, self.cls = xyxy, conf, cls.astype(np.float32)
        self.xywh = (
            np.c_[(xyxy[:, :2] + xyxy[:, 2:]) / 2, xyxy[:, 2:] - xyxy[:, :2]]
            if len(xyxy)
            else np.zeros((0, 4), np.float32)
        )

    def __len__(self) -> int:
        return len(self.conf)

    def __getitem__(self, i: np.ndarray | slice) -> Dets:
        return Dets(self.xyxy[i], self.conf[i], self.cls[i])


class StreamTracker:
    def __init__(self, tracker_args: object, first_tid: int = 0):
        """Ids continue after first_tid: a new tracker must not reuse a stream's track ids."""
        from ultralytics.trackers.bot_sort import BOTSORT  # imports torch; only the tracker code runs

        self.botsort = BOTSORT(tracker_args)
        self.first_tid = first_tid

    def update(self, xyxy: np.ndarray, conf: np.ndarray, cls: np.ndarray, img: np.ndarray) -> np.ndarray:
        out = np.asarray(self.botsort.update(Dets(xyxy, conf, cls), img), dtype=np.float64).reshape(-1, 8)
        out[:, 4] += self.first_tid
        return out
