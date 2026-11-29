"""One incoming MPEG-TS stream: bytes in, (frame, tel) pairs out, joined on PTS. Demux runs on its own thread."""

from __future__ import annotations

import io
import logging
import queue
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field

import av
import numpy as np
from av.error import FFmpegError
from PIL import Image

from blade_common import klv

log = logging.getLogger("ingest.source")
# FFmpeg's H.264 parser holds each frame until the next starts (one frame of latency). The uplink
# writes one access unit per PES, so it is off. Without the parser nothing re-joins what the demuxer cuts,
# so its packet limit (default 200 KiB, smaller than a 1080p keyframe) is raised: a cut frame decodes as
# a top half over garbage. 4 MiB: each in-flight frame of unknown length gets a buffer this big.
DEMUX_OPTIONS = {
    "probesize": "1000000",
    "analyzeduration": "300000",
    "fflags": "+noparse+nofillin",
    "max_packet_size": str(4 << 20),
}


class PipeReader(io.RawIOBase):
    """A file to read from that blocks until bytes are fed in; feeding None ends it."""

    def __init__(self, maxsize: int = 256):
        self.chunks: queue.Queue[bytes | None] = queue.Queue(maxsize)
        self._buf = b""
        self._eof = False

    def readable(self) -> bool:
        return True

    def feed(self, chunk: bytes | None, block: bool = True, timeout: float | None = None) -> bool:
        """Queues a chunk for read(). Returns False when the queue stayed full (block off, or timeout passed)."""
        try:
            self.chunks.put(chunk, block=block, timeout=timeout)
            return True
        except queue.Full:
            return False

    def read(self, n: int = -1) -> bytes:
        while not self._buf and not self._eof:
            chunk = self.chunks.get()
            if chunk is None:
                self._eof = True
                break
            self._buf = chunk
        if n is None or n < 0:
            n = len(self._buf)
        out, self._buf = self._buf[:n], self._buf[n:]
        return out


@dataclass
class _OpenPes:
    pts: int
    payload: bytearray
    size: int


class TelemetryTap:
    """Reads the KLV telemetry straight from the TS packets, a frame earlier than FFmpeg's demuxer hands it out."""

    DATA_IDS = (0xBD, 0xFC)  # PES stream ids of private and metadata streams

    def __init__(self, on_tel: Callable[[int, dict], None]):
        self.on_tel = on_tel
        self._leftover = b""
        self._open: dict[int, _OpenPes] = {}  # pid -> its PES being collected
        self._ignored_pids: set[int] = {0, 0x11, 0x1FFF}  # PAT, SDT, null; video PIDs get added

    def feed(self, data: bytes) -> None:
        """Reads the TS packets in data (after what was left over from the last call) and calls on_tel(pts, tel) for
        each complete telemetry packet."""
        b = self._leftover + data
        i = b.find(b"\x47") if b[:1] != b"\x47" else 0
        if i < 0:
            self._leftover = b""
            return
        end = i + (len(b) - i) // 188 * 188
        for o in range(i, end, 188):
            pkt = b[o : o + 188]
            if pkt[0] != 0x47:
                continue
            pid = (pkt[1] & 0x1F) << 8 | pkt[2]
            if pid in self._ignored_pids or not pkt[3] & 0x10:
                continue
            j = 4 + (1 + pkt[4] if pkt[3] & 0x20 else 0)  # after the adaptation field
            if pkt[1] & 0x40:
                self._open.pop(pid, None)
                if pkt[j : j + 3] != b"\x00\x00\x01" or pkt[j + 3] not in self.DATA_IDS:
                    self._ignored_pids.add(pid)
                    continue
                length = pkt[j + 4] << 8 | pkt[j + 5]
                header_len = pkt[j + 8]
                if not pkt[j + 7] & 0x80 or not length:
                    continue  # no PTS, or no length: leave it to the demuxer
                t = pkt[j + 9 : j + 14]
                pts = ((t[0] >> 1) & 7) << 30 | t[1] << 22 | (t[2] >> 1) << 15 | t[3] << 7 | t[4] >> 1
                self._open[pid] = _OpenPes(pts, bytearray(pkt[j + 9 + header_len :]), length - 3 - header_len)
            elif pid in self._open:
                self._open[pid].payload += pkt[j:]
            else:
                continue
            pes = self._open[pid]
            if len(pes.payload) >= pes.size:
                del self._open[pid]
                tel = klv.decode_tel(bytes(pes.payload[: pes.size]))
                if tel is not None:
                    self.on_tel(pes.pts, tel)
        self._leftover = b[end:]


@dataclass
class Paired:
    """One video frame, as JPEG, with its tel record."""

    sid: str
    tel: dict
    jpeg: bytes
    jpeg_size: tuple[int, int]
    t_in: float
    t_out: float


@dataclass
class Source:
    """One incoming stream and the thread that demuxes it."""

    key: str  # "udp:<ip>:<port>", "tcp:..." or "push:<sid>"
    kind: str  # live | replay
    sid_override: str | None = None
    wid: str | None = None
    jpeg_w: int = 1280
    jpeg_h: int = 720
    jpeg_quality: int = 85
    on_frame: Callable[[Paired], None] | None = None
    assign: Callable[[Source, dict], None] | None = None  # sets sid, wid and drone from the first tel record
    on_sid: Callable[[Source], None] | None = None
    pipe: PipeReader = field(default_factory=PipeReader)
    sid: str | None = None
    drone: str | None = None  # the drone's name shown
    joined: tuple[str, str, str] | None = None  # (mission, map, name asked for) its world and sid were picked by
    started: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    frames: int = 0
    unpaired: int = 0
    decode_errors: int = 0
    codec: str | None = None
    size: tuple[int, int] | None = None
    done: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self):
        self.sid = self.sid_override
        self._tel_by_pts: OrderedDict[int, dict] = OrderedDict()
        self._waiting: deque[tuple[int | None, av.VideoFrame, float]] = deque()  # (pts, frame, t_in) without tel yet
        self.tap = TelemetryTap(self._tap_tel)
        self.thread = threading.Thread(target=self._run, name=f"demux-{self.key}", daemon=True)
        self.thread.start()

    def feed(self, chunk: bytes, block: bool = False) -> bool:
        """Hands a chunk of the stream to the demux thread. Returns False when its queue was full (chunk dropped)."""
        self.last_seen = time.time()
        try:
            self.tap.feed(chunk)
        except Exception:
            log.exception("%s: telemetry tap", self.key)
        return self.pipe.feed(chunk, block=block)

    def _tap_tel(self, pts: int, tel: dict) -> None:
        self._tel_by_pts[pts] = tel
        if self.sid is None:
            self._set_sid(tel)

    def close(self) -> None:
        """Ends the stream: the demux thread finishes what it has and stops."""
        self.pipe.feed(None, block=True, timeout=5)

    def _run(self) -> None:
        try:
            container = av.open(self.pipe, format="mpegts", mode="r", options=DEMUX_OPTIONS)
        except Exception as e:
            log.warning("%s: not an MPEG-TS stream (%s)", self.key, e)
            self.done.set()
            return
        video = container.streams.video[0] if container.streams.video else None
        if video is None:
            log.warning("%s: no video stream", self.key)
            self.done.set()
            return
        video.thread_type = "NONE"  # frame threads add a frame of delay each
        self.codec = video.codec_context.name
        log.info(
            "%s: %s video, %d data stream(s)", self.key, self.codec, sum(s.type == "data" for s in container.streams)
        )
        try:
            for pkt in container.demux():
                if pkt.stream.type == "data":
                    if pkt.size and pkt.pts is not None:
                        tel = klv.decode_tel(bytes(pkt))
                        if tel is not None:
                            self._add_tel(pkt.pts, tel)
                elif pkt.stream.index == video.index:
                    t_in = time.time()
                    try:
                        frames = video.decode(pkt)
                    except FFmpegError:
                        self.decode_errors += 1
                        continue
                    for frame in frames:
                        self._waiting.append((frame.pts, frame, t_in))
                    self._match()
            try:
                for frame in video.decode(None):
                    self._waiting.append((frame.pts, frame, time.time()))
            except FFmpegError:
                pass
            while self._waiting:
                n = len(self._waiting)
                self._match()
                if len(self._waiting) == n:  # no telemetry for the head frame: drop it
                    self._waiting.popleft()
                    self.unpaired += 1
        except Exception:
            log.exception("%s: demux stopped", self.key)
        finally:
            container.close()
            self.done.set()
            log.info(
                "%s (%s): ended after %d frames, %d unpaired, %d decode errors",
                self.key,
                self.sid,
                self.frames,
                self.unpaired,
                self.decode_errors,
            )

    def name(self, tel: dict) -> str:
        """Returns the drone's name: the uplink's --drone, sent in every telemetry record."""
        return tel["drone"]

    def _set_sid(self, tel: dict) -> None:
        """Gives the stream its ids from its first tel record (`assign` picks them; without it, the drone's name)."""
        if self.assign:
            self.assign(self, tel)
        else:
            self.sid = self.drone = self.name(tel)
        if self.on_sid:
            self.on_sid(self)

    def _add_tel(self, pts: int, tel: dict) -> None:
        """Keeps the demuxer's copy of a tel record: late, or the only one when the tap could not read it."""
        self._tel_by_pts.setdefault(pts, tel)
        while len(self._tel_by_pts) > 240:
            self._tel_by_pts.popitem(last=False)
        if self.sid is None:
            self._set_sid(tel)
        self._match()

    def _match(self) -> None:
        """Sends the waiting frames whose tel record is in, oldest first; a frame waits at most 8 frames for it."""
        while self._waiting:
            pts, frame, t_in = self._waiting[0]
            tel = None if pts is None else self._tel_by_pts.pop(pts, None)
            if tel is None:
                if len(self._waiting) <= 8:  # give a late tel packet a few frames
                    return
                self._waiting.popleft()
                self.unpaired += 1
                continue
            self._waiting.popleft()
            self._emit(frame, tel, t_in)

    def _emit(self, frame: av.VideoFrame, tel: dict, t_in: float) -> None:
        """Converts the frame to JPEG and hands it to on_frame with its tel record."""
        self.size = (frame.width, frame.height)
        rgb = frame.reformat(width=self.jpeg_w, height=self.jpeg_h, format="rgb24").to_ndarray()
        buf = io.BytesIO()
        Image.fromarray(np.ascontiguousarray(rgb)).save(buf, "JPEG", quality=self.jpeg_quality)
        self.frames += 1
        if self.on_frame:
            self.on_frame(Paired(self.sid or "?", tel, buf.getvalue(), (self.jpeg_w, self.jpeg_h), t_in, time.time()))

    def info(self) -> dict:
        """Returns the stream's state for GET /sources."""
        age = max(time.time() - self.started, 1e-6)
        return {
            "sid": self.sid,
            "drone": self.drone,
            "key": self.key,
            "kind": self.kind,
            "wid": self.wid,
            "mission": self.joined[0] if self.joined else None,
            "video": self.codec,
            "size": self.size,
            "frames": self.frames,
            "fps_avg": round(self.frames / age, 1),
            "unpaired": self.unpaired,
            "decode_errors": self.decode_errors,
            "started": self.started,
            "last_seen": self.last_seen,
            "alive": not self.done.is_set(),
        }
