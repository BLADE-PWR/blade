"""Receives the zpi_telemetry records from the game and forwards sim truth to the server."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time

log = logging.getLogger("uplink.telemetry")
RESEND_REGISTRY_S = 10.0


class Telemetry:
    def __init__(self, listen: tuple[str, int], drone: str, mission: str, truth_to: tuple[str, int], wrap: int):
        self.drone, self.mission = drone, mission
        self.wrap = wrap
        self.by_frame: dict[int, dict] = {}  # frame number % wrap -> tel record
        self.spawns: dict[int, dict] = {}  # object id -> spawn record
        self._truth_parts: dict[int, dict[int, list]] = {}  # frame -> part number -> rows
        self.counts = {"tel": 0, "truth": 0, "spawn": 0, "event": 0, "bad": 0}
        self.truth_to = truth_to
        self.truth_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.listen_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.listen_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
        self.listen_sock.bind(listen)
        self._stop = threading.Event()
        threading.Thread(target=self._run, name="telemetry", daemon=True).start()
        threading.Thread(target=self._resend, name="registry", daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        self.listen_sock.close()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                raw = self.listen_sock.recv(65536)
            except OSError:
                return
            parts = raw.split(b"|", 2)
            if len(parts) != 3 or parts[0] != b"ZPI":
                self.counts["bad"] += 1
                continue
            kind = parts[1].decode(errors="replace")
            if kind not in ("tel", "truth", "spawn", "event"):
                continue
            try:
                rec = json.loads(parts[2].replace(b"\\", b"/"))  # Arma's backslashes are not valid JSON escapes
            except ValueError:
                self.counts["bad"] += 1
                continue
            self.counts[kind] += 1
            if kind == "tel":
                self.by_frame[rec["frame"] % self.wrap] = rec
            elif kind == "spawn":
                self.spawns[rec["id"]] = rec
                self._send("spawn", rec)
            elif kind == "truth":
                self._reassemble(rec)
            else:
                self._send("event", rec)

    def _reassemble(self, rec: dict) -> None:
        """A truth record is split across datagrams."""
        frame = rec["frame"]
        held = self._truth_parts.setdefault(frame, {})
        held[rec["part"]] = rec["objs"]
        if len(held) == rec["parts"]:
            objs = [row for k in sorted(held) for row in held[k]]
            del self._truth_parts[frame]
            self._send("truth", {"frame": frame, "t_game": rec.get("t_game"), "objs": objs})
        if len(self._truth_parts) > 64:  # frames whose last parts never came
            for f in sorted(self._truth_parts)[:-32]:
                del self._truth_parts[f]

    def _send(self, kind: str, rec: dict) -> None:
        msg = json.dumps(
            {"drone": self.drone, "mission": self.mission, "kind": kind, "t": time.time(), "rec": rec},
            separators=(",", ":"),
        ).encode()
        try:
            self.truth_sock.sendto(msg, self.truth_to)
        except OSError as e:
            log.debug("truth send failed: %s", e)

    def _resend(self) -> None:
        while not self._stop.wait(RESEND_REGISTRY_S):
            for rec in list(self.spawns.values()):
                self._send("spawn", rec)
