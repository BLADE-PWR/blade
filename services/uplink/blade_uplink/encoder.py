"""H.264 + one KLV telemetry packet per frame (same PTS) in one MPEG-TS stream. No B-frames, an IDR every second.
The packet holds our JSON tel item and the same telemetry as a MISB ST 0601 UAS Datalink LS (blade_common.misb)."""

from __future__ import annotations

import fractions
import logging

import av
import numpy as np

from blade_common import klv, misb

log = logging.getLogger("uplink.encoder")
TIME_BASE = fractions.Fraction(1, 90000)


def pick_encoder(name: str) -> str:
    """Returns name, or for "auto" the first H.264 encoder that opens on this machine (NVENC, else x264)."""
    if name != "auto":
        return name
    for codec in ("h264_nvenc", "libx264"):
        try:
            c = av.CodecContext.create(codec, "w")
            c.width, c.height, c.pix_fmt, c.time_base = 256, 256, "yuv420p", TIME_BASE  # NVENC refuses 64x64
            c.open()
            return codec
        except Exception:
            continue
    raise RuntimeError("no H.264 encoder available (h264_nvenc, libx264)")


class TsWriter:
    """Writes frames into `sink`, a file-like object (write, close); a sink with end_frame(keyframe) is told when
    each frame is complete."""

    def __init__(
        self, sink, drone: str, width: int, height: int, fps: int = 60, bitrate: str = "8M", encoder: str = "auto"
    ):
        self.sink = sink
        # write each packet at once, and set the PES length so the receiver need not wait for the next PES
        self.out = av.open(sink, "w", format="mpegts", options={"flush_packets": "1", "omit_video_pes_length": "0"})
        self.out.metadata["service_name"] = drone
        self.out.metadata["service_provider"] = "blade"
        codec = pick_encoder(encoder)
        v = self.out.add_stream(codec, rate=fps)
        assert isinstance(v, av.VideoStream)
        v.width, v.height, v.pix_fmt = width, height, "yuv420p"
        v.time_base = TIME_BASE
        v.codec_context.time_base = TIME_BASE  # else PTS are rounded to 1/fps and capture jitter collides them
        v.bit_rate = _parse_bitrate(bitrate)
        if codec == "h264_nvenc":
            v.options = {
                "preset": "p1",
                "tune": "ull",
                "zerolatency": "1",
                "bf": "0",
                "g": str(fps),
                "rc": "cbr",
                "delay": "0",
            }
        else:
            v.options = {
                "preset": "ultrafast",
                "tune": "zerolatency",
                "bf": "0",
                "g": str(fps),
                "x264-params": f"keyint={fps}:min-keyint={fps}:scenecut=0",
            }
        self.video = v
        self.klv_stream = self.out.add_data_stream("klv")
        self.klv_stream.time_base = TIME_BASE
        self.first_capture: float | None = None
        self.last_pts = 0  # first PTS is 1, so the first telemetry DTS (PTS - 1) is not negative
        log.info("encoder %s, %dx%d @ %d fps, %s", codec, width, height, fps, bitrate)

    def write(self, image_bgr: np.ndarray, tel: dict, t_capture: float) -> None:
        """Encodes one frame with its tel record, timed by t_capture (epoch s)."""
        if self.first_capture is None:
            self.first_capture = t_capture
        pts = max(int(round((t_capture - self.first_capture) * 90000)), self.last_pts + 1)
        # FFmpeg's interleaver releases a packet only while every stream has one queued. Writing
        # tel (DTS N-1), video (DTS N), then a tiny pad (PTS N+1) makes all of frame N leave in this
        # call; otherwise tel or video waits for the next frame.
        self._write_klv(klv.encode_tel(tel) + (misb.encode_0601(tel) or b""), pts, dts=pts - 1)
        frame = av.VideoFrame.from_ndarray(image_bgr, format="bgr24")
        frame.pts, frame.time_base = pts, TIME_BASE
        keyframe = False
        for pkt in self.video.encode(frame):
            keyframe |= pkt.is_keyframe
            self.out.mux(pkt)
        self._write_klv(klv.encode(klv.PAD_KEY, b""), pts + 1)
        self.last_pts = pts + 1
        end = getattr(self.sink, "end_frame", None)
        if end:
            end(keyframe)

    def _write_klv(self, payload: bytes, pts: int, dts: int | None = None) -> None:
        p = av.Packet(payload)
        p.stream, p.pts, p.dts, p.time_base = self.klv_stream, pts, pts if dts is None else dts, TIME_BASE
        self.out.mux(p)

    def close(self) -> None:
        try:
            for pkt in self.video.encode():
                self.out.mux(pkt)
            self.out.close()
        finally:
            self.sink.close()


def _parse_bitrate(s: str) -> int:
    """Returns a bitrate like "8M" or "500k" in bit/s."""
    s = s.strip().upper()
    mult = {"K": 1_000, "M": 1_000_000}.get(s[-1], 1)
    return int(float(s[:-1] if s[-1] in "KM" else s) * mult)
