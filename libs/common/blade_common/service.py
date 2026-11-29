"""What every service needs: settings from the environment, logging, per-stream diag and starting uvicorn."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
from collections import defaultdict
from dataclasses import dataclass, field

from nats.aio.client import Client as NATS

from .bus import json_bytes
from .contracts import DiagData, StreamDiag

log = logging.getLogger("blade")


def env_str(name: str, default: str) -> str:
    return os.environ.get(name, default)


def env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def env_float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def env_bool(name: str, default: bool) -> bool:
    """Returns the variable as a bool: it must be 0 or 1, anything else raises ValueError."""
    v = os.environ.get(name)
    if v is None:
        return default
    if v not in ("0", "1"):
        raise ValueError(f"{name} must be 0 or 1, got {v!r}")
    return v == "1"


def setup_logging() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )


@dataclass
class _StreamCounts:
    frames_in: int = 0
    frames_out: int = 0
    dropped: int = 0
    skipped: int = 0
    queue: int = 0
    latencies: list[float] = field(default_factory=list)
    min_delay: float | None = None


class Diag:
    """Counts frames per stream and publishes the rates as diag.<service> once a second."""

    def __init__(self, service: str):
        self.service = service
        self.instance = os.environ.get("INSTANCE", socket.gethostname())
        self._counts: dict[str, _StreamCounts] = defaultdict(_StreamCounts)
        self._since = time.time()

    def got(self, sid: str, n: int = 1) -> None:
        self._counts[sid].frames_in += n

    def sent(self, sid: str, n: int = 1, latency_s: float | None = None) -> None:
        c = self._counts[sid]
        c.frames_out += n
        if latency_s is not None:
            c.latencies.append(latency_s)

    def arrival_delay(self, sid: str, delay_s: float) -> None:
        """Records how long after its capture a frame arrived; diag reports the smallest per second."""
        c = self._counts[sid]
        c.min_delay = delay_s if c.min_delay is None else min(c.min_delay, delay_s)

    def drop(self, sid: str, n: int = 1) -> None:
        self._counts[sid].dropped += n

    def skip(self, sid: str, n: int = 1) -> None:
        self._counts[sid].skipped += n

    def queue(self, sid: str, depth: int) -> None:
        self._counts[sid].queue = depth

    def snapshot(self) -> DiagData:
        """Returns the rates since the last snapshot and starts counting again (keeping each stream's queue depth)."""
        t = time.time()
        dt = max(t - self._since, 1e-6)
        self._since = t
        streams = {}
        for sid, c in self._counts.items():
            lat = sorted(c.latencies)
            streams[sid] = StreamDiag(
                fps_in=round(c.frames_in / dt, 1),
                fps_out=round(c.frames_out / dt, 1),
                queue=c.queue,
                dropped=c.dropped,
                skipped=c.skipped,
                latency_ms=round(lat[len(lat) // 2] * 1000, 1) if lat else None,
                clock_ms=None if c.min_delay is None else round(c.min_delay * 1000, 1),
            )
        self._counts = defaultdict(
            _StreamCounts,
            {
                sid: _StreamCounts(queue=c.queue)
                for sid, c in self._counts.items()
                if c.frames_in or c.frames_out or c.queue
            },
        )
        return DiagData(service=self.service, instance=self.instance, streams=streams)

    async def run(self, nc: NATS, period: float = 1.0) -> None:
        """Publishes a snapshot every `period` seconds, forever."""
        while True:
            await asyncio.sleep(period)
            try:
                snap = self.snapshot()
                await nc.publish(
                    f"diag.{self.service}", json_bytes({"ts": {}, "data": snap.model_dump(exclude_none=True)})
                )
            except Exception:
                log.exception("diag publish failed")


def run_app(app_path: str, default_port: int) -> None:
    """Starts the FastAPI app `module:app` with uvicorn on HOST and PORT (default_port when PORT is not set)."""
    import uvicorn

    setup_logging()
    uvicorn.run(
        app_path,
        host=env_str("HOST", "0.0.0.0"),
        port=env_int("PORT", default_port),
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
    )
