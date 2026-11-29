"""A replay plays a mission recording back into one world, all on one clock (clock.py). Each drone is pushed into
ingest (POST /push/{sid}?wid=) with its truth sent to the truth port: segment after segment (one per connection it
had live, each its own MPEG-TS stream, so each its own push), each when the clock reaches it. A drone that joined
the mission later, or came back after a gap, does so on the timeline as it did live. From ingest onwards the drones
look like live ones. Control: pause, speed, seek, step N frames, loop."""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import json
import logging
import socket
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .clock import ReplayClock
from .recording import frame_ends, load_index, load_truth

log = logging.getLogger("sessions.replay")


@dataclass
class TrackSpec:
    name: str  # the drone's name in the recording
    dir: Path  # its stream.ts, index.jsonl, truth.jsonl
    start_s: float  # where it starts on the mission's timeline


class Track:
    """One segment of one drone: its recorded chunks, sent when the clock reaches their time on the mission's
    timeline."""

    def __init__(self, spec: TrackSpec, sid: str, send_truth: bool):
        self.name, self.dir, self.start_s, self.sid = spec.name, spec.dir, spec.start_s, sid
        self.index = load_index(self.dir)
        if not self.index:
            raise ValueError(f"{self.dir}: empty index")
        t0 = self.index[0]["t"]
        self.times = [e["t"] - t0 for e in self.index]  # s from the track's own start
        self.offsets = [e["o"] for e in self.index]
        self.size = self.index[-1]["o"] + self.index[-1]["n"]
        self.truth = (
            sorted((dict(r, t=r["t"] - t0) for r in load_truth(self.dir)), key=lambda r: r["t"]) if send_truth else []
        )
        self.truth_times = [r["t"] for r in self.truth]
        self.end_s = self.start_s + self.times[-1]
        self.frames: list[int] | None = None  # frame_ends, loaded on the first step
        self.steps = 0  # the clock's steps this track has sent
        self.done_at = -1  # the clock's generation when it last played to its end
        self.error: str | None = None

    def _chunk_at(self, byte: int) -> int:
        return max(bisect.bisect_right(self.offsets, byte) - 1, 0)

    def _time_at(self, byte: int) -> float:
        return self.times[self._chunk_at(byte)]

    def _byte_at(self, t: float) -> int:
        """Returns the byte offset of the chunk playing at mission time t: the first one before the track starts, the
        end once it is over."""
        rel = t - self.start_s
        if rel > self.times[-1]:
            return self.size
        return self.offsets[max(bisect.bisect_right(self.times, rel) - 1, 0)]

    async def body(
        self, clock: ReplayClock, send_truth: Callable[[str, dict], None], segments: list[Track] | None = None
    ) -> AsyncIterator[bytes]:
        """Yields the segment's bytes as the clock reaches them, sending its truth along. It ends when the clock jumps
        to another of the drone's segments (segments, in order), or when it is done and another one follows."""
        segments = segments or [self]
        f = open(self.dir / "stream.ts", "rb")

        def read(a: int, b: int) -> bytes:
            f.seek(a)
            return f.read(b - a)

        next_truth = 0  # index into self.truth

        def truth_until(rel: float) -> None:
            nonlocal next_truth
            while next_truth < len(self.truth) and self.truth[next_truth]["t"] <= rel:
                if self.truth[next_truth]["kind"] != "spawn":
                    send_truth(self.sid, self.truth[next_truth])
                next_truth += 1

        try:
            while True:  # once per jump (the start, a seek, a loop)
                gen = clock.generation
                if segment_at(segments, clock.position()) is not self:
                    return  # the jump went to another segment: its own push
                byte = self._byte_at(clock.position())
                for r in self.truth:  # every spawn first, before any truth record mentions it
                    if r["kind"] == "spawn":
                        send_truth(self.sid, r)
                next_truth = bisect.bisect_left(self.truth_times, self._time_at(byte))
                self.steps = clock.steps
                while byte < self.size:
                    if self.steps != clock.steps:  # paused, and frames asked for: send this track's next ones
                        n, self.steps = clock.steps - self.steps, clock.steps
                        if self.start_s > clock.position():  # the drone has not joined the mission yet
                            continue
                        if self.frames is None:
                            self.frames = await asyncio.to_thread(frame_ends, self.dir / "stream.ts")
                        k = bisect.bisect_right(self.frames, byte)  # frames already complete
                        if self.frames:
                            target = self.frames[min(k + n - 1, len(self.frames) - 1)]
                            if target > byte:
                                truth_until(self._time_at(target))
                                yield read(byte, target)
                                byte = target
                        clock.stepped_to(self.start_s + self._time_at(byte))
                        continue
                    i = self._chunk_at(byte)
                    why = await clock.wait_until(self.start_s + self.times[i], gen, self.steps)
                    if why == "jumped":
                        break
                    if why == "step":
                        continue
                    truth_until(self.times[i])
                    end = self.offsets[i] + self.index[i]["n"]
                    yield read(byte, end)  # from byte: a step may have sent the start of this chunk
                    byte = end
                else:
                    if self is not segments[-1]:
                        self.done_at = clock.generation
                        return  # done, and the drone's next segment is another push
                    await clock.jumped(gen)  # the drone's last: wait for a seek or a loop
        finally:
            f.close()


def segment_at(segments: list[Track], t: float) -> Track | None:
    """Returns the drone's segment for mission time t: the one playing then, else the next one; None after its last."""
    return next((s for s in segments if t <= s.end_s), None)


@dataclass
class Replay:
    """One recording playing into one world."""

    recording: str
    wid: str
    tracks: list[Track]  # every segment of every drone
    ingest_url: str
    truth_addr: tuple[str, int]
    speed: float = 1.0
    loop: bool = False
    offset_s: float = 0.0
    started: float | None = None  # epoch s when the recording started: the real time of position 0
    state: str = "playing"  # or stopped, failed; playing covers paused (info tells them apart)
    loops: int = 0
    error: str | None = None
    _tasks: list[asyncio.Task] = field(default_factory=list)

    def __post_init__(self):
        self.drones: dict[str, list[Track]] = {}  # drone name -> its segments, in order
        for t in sorted(self.tracks, key=lambda t: t.start_s):
            self.drones.setdefault(t.name, []).append(t)
        self.duration_s = max(t.end_s for t in self.tracks)
        self.clock = ReplayClock(self.duration_s, self.speed, self.loop, self.offset_s)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._conduct(), name=f"replay-{self.wid}")]
        self._tasks += [
            asyncio.create_task(self._push(segs), name=f"replay-{self.wid}-{segs[0].sid}")
            for segs in self.drones.values()
        ]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.state = "stopped"

    def patch(
        self,
        paused: bool | None = None,
        speed: float | None = None,
        seek_s: float | None = None,
        step: int | None = None,
        loop: bool | None = None,
    ) -> None:
        """Changes the playback: pause, speed, seek (s on the timeline), step N frames, loop."""
        if loop is not None:
            self.clock.set_loop(loop)
        if speed is not None and speed > 0:
            self.clock.set_speed(speed)
        if seek_s is not None:
            self.clock.seek(seek_s)
        if step:
            self.clock.step(int(step))
        elif paused is not None:
            self.clock.set_paused(paused)

    def info(self) -> dict:
        """Returns the replay's state for GET /replays."""
        c = self.clock
        state = self.state if self.state in ("stopped", "failed") else "paused" if c.paused else "playing"
        return {
            "wid": self.wid,
            "recording": self.recording,
            "started": self.started,
            "state": state,
            "position_s": round(c.position(), 3),
            "duration_s": round(self.duration_s, 2),
            "speed": c.speed,
            "paused": c.paused,
            "loop": c.loop,
            "loops": self.loops,
            "generation": c.generation,
            "error": self.error,
            "drones": [
                {
                    "name": name,
                    "sid": segs[0].sid,
                    "start_s": round(segs[0].start_s, 3),
                    "segments": [[round(s.start_s, 3), round(s.end_s, 3)] for s in segs],
                    "error": next((s.error for s in segs if s.error), None),
                }
                for name, segs in self.drones.items()
            ],
        }

    def _send_truth(self, sid: str, r: dict) -> None:
        """Sends one recorded sim truth record to ingest under the replay's ids."""
        msg = {"sid": sid, "wid": self.wid, "kind": r["kind"], "t": time.time(), "rec": r["rec"]}
        try:
            self.sock.sendto(json.dumps(msg, separators=(",", ":")).encode(), self.truth_addr)
        except OSError as e:
            log.debug("truth send: %s", e)

    async def _conduct(self) -> None:
        """Handles the end of the timeline, forever: goes round with loop, else waits there paused like a player."""
        c = self.clock
        while True:
            gen = c.generation
            if await c.wait_until(self.duration_s, gen) != "reached":
                continue
            if c.loop and self.duration_s > 0:  # an empty recording would go round without ever waiting
                self.loops += 1
                c.seek(0.0)
            else:
                c.end()
                await c.jumped(gen)

    async def _push(self, segments: list[Track]) -> None:
        """Pushes one drone into ingest: each of its segments in a push of its own, the one the clock is at or comes
        to next."""
        c, first = self.clock, segments[0]
        url = f"{self.ingest_url}/push/{first.sid}"
        seg = segment_at(segments, c.position())
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5)) as client:
                while True:
                    if seg is None:  # after its last segment: until a seek or a loop brings it back
                        await c.jumped(c.generation)
                        seg = segment_at(segments, c.position())
                        continue
                    r = await client.post(
                        url, params={"wid": self.wid}, content=seg.body(c, self._send_truth, segments)
                    )
                    r.raise_for_status()
                    if seg.done_at == c.generation:  # it played to its end: the next one
                        i = segments.index(seg) + 1
                        seg = segments[i] if i < len(segments) else None
                    else:  # the clock jumped to another segment
                        seg = segment_at(segments, c.position())
        except asyncio.CancelledError:
            raise
        except Exception as e:
            first.error = self.error = f"{first.name}: {e}"
            self.state = "failed"
            log.exception("replay %s, drone %s failed", self.wid, first.name)
