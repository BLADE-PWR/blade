"""uplink: runs on the Arma PC and turns the game into a drone stream: screen -> frame-number bar -> pair
with tel from UDP :5005 -> H.264 + tel (same PTS) -> MPEG-TS to ingest; sim truth -> the truth port."""

from __future__ import annotations

import argparse
import contextlib
import logging
import signal
import time

from av.error import FFmpegError

import frame_code
from blade_common import ports
from blade_common.service import setup_logging

from .encoder import TsWriter
from .telemetry import Telemetry
from .transport import TcpSink, UdpSink

log = logging.getLogger("uplink")


TEL_LISTEN = ("127.0.0.1", 5005)  # where the zpi_telemetry extension sends
UDP_MTU = 1280  # Tailscale/VPN-safe; costs one TS packet per datagram on a plain LAN
TCP_MAX_QUEUE_S = 0.5  # seconds of video that may wait before skipping to the next keyframe
# after an encoder failure the new stream waits until ingest has let the old connection go (longer than its
# SOURCE_IDLE_S), so the drone keeps its id instead of showing up as a second uplink (uav1-2)
RESTART_WAIT_S = 4.0


def main(argv: list[str] | None = None) -> int:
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
    ap.add_argument("--bar-bits", type=int, default=12, help="data squares in the frame bar")
    ap.add_argument("--bar-size", type=int, default=4, help="bar square side, screen px")
    args = ap.parse_args(argv)
    setup_logging()

    fps = args.fps
    bar = frame_code.Bar(0, 0, args.bar_size, args.bar_bits)
    telemetry = Telemetry(TEL_LISTEN, args.drone, args.mission, (args.server, ports.TRUTH_UDP), wrap=bar.wrap)
    import comtypes  # Windows only, like dxcam (DXGI desktop duplication), so imported here and not at the top
    import dxcam

    screen = dxcam.create(output_idx=0, output_color="BGR")  # monitor 0, whole screen

    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    def new_sink() -> TcpSink | UdpSink:
        if args.transport == "tcp":
            return TcpSink(args.server, ports.VIDEO_UDP, fps, TCP_MAX_QUEUE_S)
        return UdpSink(args.server, ports.VIDEO_UDP, UDP_MTU)

    sink = new_sink()
    writer: TsWriter | None = None
    period, next_grab = 1.0 / fps, 0.0
    last_frame = None
    empty_stats = {"paired": 0, "dup": 0, "unreadable": 0, "no_tel": 0, "enc_ms": 0.0}
    stats = dict(empty_stats)
    last_report = time.time()
    log.info(
        "uplink %s -> %s:%d (video, %s), :%d (truth); telemetry on %s:%d",
        args.drone,
        args.server,
        ports.VIDEO_UDP,
        args.transport,
        ports.TRUTH_UDP,
        *TEL_LISTEN,
    )
    try:
        while not stop:
            now = time.time()
            if now - last_report >= 5:
                dt = now - last_report
                log.info(
                    "paired %.1f fps | dup %d unreadable %d no-tel %d | encode %.1f ms | %.1f Mbit/s | %s | tel %s",
                    stats["paired"] / dt,
                    stats["dup"],
                    stats["unreadable"],
                    stats["no_tel"],
                    stats["enc_ms"] / max(stats["paired"], 1),
                    sink.bytes * 8 / dt / 1e6,
                    sink.stats(),
                    telemetry.counts,
                )
                stats = dict(empty_stats)
                sink.bytes = 0
                last_report = now

            if now < next_grab:
                time.sleep(next_grab - now)
                continue
            try:
                image = screen.grab()
            except comtypes.COMError as e:  # e.g. DXGI_ERROR_INVALID_CALL, which dxcam does not recover from
                log.warning("screen capture failed (%s); starting it again", e)
                screen.release()
                time.sleep(0.5)
                screen = dxcam.create(output_idx=0, output_color="BGR")
                continue
            if image is None:
                time.sleep(0.001)
                continue
            t_capture = time.time()
            number = frame_code.decode(image, bar)
            if number is None:
                stats["unreadable"] += 1
                continue
            if number == last_frame:  # the same game frame grabbed twice
                stats["dup"] += 1
                continue
            last_frame = number
            record = telemetry.by_frame.get(number)
            if record is None:
                stats["no_tel"] += 1
                continue
            image = frame_code.strip(image, bar)
            if writer is None:
                writer = TsWriter(sink, args.drone, image.shape[1], image.shape[0], fps, args.bitrate)
            record = dict(record, drone=args.drone, mission=args.mission, t_capture=round(t_capture, 6))
            t0 = time.perf_counter()
            try:
                writer.write(image, record, t_capture)
            except FFmpegError as e:  # e.g. the GPU encoder failing mid-run: start a new stream
                log.warning("encoder failed (%s); starting a new stream in %.0f s", e, RESTART_WAIT_S)
                with contextlib.suppress(Exception):
                    writer.close()  # closes the connection too
                writer, sink = None, new_sink()
                time.sleep(RESTART_WAIT_S)
                continue
            stats["enc_ms"] += (time.perf_counter() - t0) * 1000
            stats["paired"] += 1
            next_grab = max(next_grab + period, now)
    finally:
        if writer:
            writer.close()
        else:
            sink.close()
        screen.release()
        telemetry.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
