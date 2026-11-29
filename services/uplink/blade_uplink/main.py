"""uplink: runs on the Arma PC and turns the game into a drone stream: screen -> frame-number bar -> pair
with tel from UDP :5005 -> H.264 + tel (same PTS) -> MPEG-TS to ingest; sim truth -> the truth port."""

from __future__ import annotations

import argparse
import contextlib
import logging
import signal
import time
from collections import defaultdict

import numpy as np
from av.error import FFmpegError

import frame_code
from blade_common import ports
from blade_common.service import setup_logging

from .encoder import TsWriter
from .telemetry import Telemetry
from .transport import TcpSink, UdpSink

log = logging.getLogger("uplink")


TEL_LISTEN = ("127.0.0.1", 5005)  # where the zpi_telemetry extension sends
BAR = frame_code.Bar(x=0, y=0, size=4, nbits=12)  # the frame-number bar the mission draws in the top-left corner
UDP_MTU = 1280  # Tailscale/VPN-safe; costs one TS packet per datagram on a plain LAN
TCP_MAX_QUEUE_S = 0.5  # seconds of video that may wait before skipping to the next keyframe
REPORT_S = 5.0
# after an encoder failure the new stream waits until ingest has let the old connection go (longer than its
# SOURCE_IDLE_S), so the drone keeps its id instead of showing up as a second uplink (uav1-2)
RESTART_WAIT_S = 4.0


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--drone", required=True, help="drone name, e.g. uav1 (the server gives it an id)")
    ap.add_argument(
        "--mission", required=True, help="mission name: drones of one mission on one map share a map picture"
    )
    ap.add_argument("--server", required=True, help="ingest host")
    ap.add_argument(
        "--transport",
        choices=["udp", "tcp"],
        default="udp",
        help="udp: lowest latency on a good LAN; tcp: resends lost packets (internet, Wi-Fi)",
    )
    ap.add_argument("--fps", type=int, default=60, help="stream frame rate")
    ap.add_argument("--bitrate", default="8M")
    return ap.parse_args(argv)


class Screen:
    """Grabs the whole of monitor 0; starts the capture again when Windows breaks it."""

    def __init__(self):
        import comtypes  # Windows only, like dxcam (DXGI desktop duplication), so imported here and not at the top
        import dxcam

        self.errors = (comtypes.COMError,)
        self.dxcam = dxcam
        self.capture = dxcam.create(output_idx=0, output_color="BGR")

    def grab(self) -> np.ndarray | None:
        """Returns the screen as BGR, or None when there is no new image yet or the capture had to restart."""
        try:
            image = self.capture.grab()
        except self.errors as e:  # e.g. DXGI_ERROR_INVALID_CALL, which dxcam does not recover from
            log.warning("screen capture failed (%s); starting it again", e)
            self.capture.release()
            time.sleep(0.5)
            self.capture = self.dxcam.create(output_idx=0, output_color="BGR")
            return None
        if image is None:
            time.sleep(0.001)
        return image

    def release(self) -> None:
        self.capture.release()


class Stream:
    """The MPEG-TS stream to ingest; starts a new one when the encoder fails."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.sink = self.new_sink()
        self.writer: TsWriter | None = None  # made with the first frame, which gives the size

    def new_sink(self) -> TcpSink | UdpSink:
        if self.args.transport == "tcp":
            return TcpSink(self.args.server, ports.VIDEO_UDP, self.args.fps, TCP_MAX_QUEUE_S)
        return UdpSink(self.args.server, ports.VIDEO_UDP, UDP_MTU)

    def send(self, image: np.ndarray, record: dict, t_capture: float) -> bool:
        """Encodes and sends one frame with its telemetry. Returns False when the encoder failed (a new stream starts
        a few seconds later)."""
        if self.writer is None:
            a = self.args
            self.writer = TsWriter(self.sink, a.drone, image.shape[1], image.shape[0], a.fps, a.bitrate)
        try:
            self.writer.write(image, record, t_capture)
        except FFmpegError as e:  # e.g. the GPU encoder failing mid-run
            log.warning("encoder failed (%s); starting a new stream in %.0f s", e, RESTART_WAIT_S)
            with contextlib.suppress(Exception):
                self.writer.close()  # closes the connection too
            self.writer, self.sink = None, self.new_sink()
            time.sleep(RESTART_WAIT_S)
            return False
        return True

    def close(self) -> None:
        if self.writer:
            self.writer.close()
        else:
            self.sink.close()


def report(stats: dict[str, float], dt: float, stream: Stream, telemetry: Telemetry) -> None:
    """Logs the last dt seconds: frames sent, frames skipped and why, encode time, bitrate."""
    log.info(
        "paired %.1f fps | dup %d unreadable %d no-tel %d | encode %.1f ms | %.1f Mbit/s | %s | tel %s",
        stats["paired"] / dt,
        stats["dup"],
        stats["unreadable"],
        stats["no_tel"],
        stats["enc_ms"] / max(stats["paired"], 1),
        stream.sink.bytes * 8 / dt / 1e6,
        stream.sink.stats(),
        telemetry.counts,
    )
    stream.sink.bytes = 0


def read_number(image: np.ndarray, last_frame: int | None, stats: dict[str, float]) -> int | None:
    """Returns the game frame number in the image's bar, or None (counted in stats) when the bar is unreadable or the
    frame is the one grabbed last time."""
    number = frame_code.decode(image, BAR)
    if number is None:
        stats["unreadable"] += 1
    elif number == last_frame:
        stats["dup"] += 1
        return None
    return number


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    setup_logging()
    telemetry = Telemetry(TEL_LISTEN, args.drone, args.mission, (args.server, ports.TRUTH_UDP), wrap=BAR.wrap)
    screen = Screen()
    stream = Stream(args)

    stop = False

    def _stop(*_args: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    log.info(
        "uplink %s -> %s:%d (video, %s), :%d (truth); telemetry on %s:%d",
        args.drone,
        args.server,
        ports.VIDEO_UDP,
        args.transport,
        ports.TRUTH_UDP,
        *TEL_LISTEN,
    )
    period, next_grab = 1.0 / args.fps, 0.0
    last_frame = None
    stats: defaultdict[str, float] = defaultdict(float)
    last_report = time.time()
    try:
        while not stop:
            now = time.time()
            if now - last_report >= REPORT_S:
                report(stats, now - last_report, stream, telemetry)
                stats.clear()
                last_report = now
            if now < next_grab:
                time.sleep(next_grab - now)
                continue
            image = screen.grab()
            if image is None:
                continue
            t_capture = time.time()
            number = read_number(image, last_frame, stats)
            if number is None:
                continue
            last_frame = number
            record = telemetry.by_frame.get(number)
            if record is None:
                stats["no_tel"] += 1
                continue
            record = dict(record, drone=args.drone, mission=args.mission, t_capture=round(t_capture, 6))
            t0 = time.perf_counter()
            if not stream.send(frame_code.strip(image, BAR), record, t_capture):
                continue
            stats["enc_ms"] += (time.perf_counter() - t0) * 1000
            stats["paired"] += 1
            next_grab = max(next_grab + period, now)
    finally:
        stream.close()
        screen.release()
        telemetry.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
