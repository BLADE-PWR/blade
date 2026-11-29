"""Recording format. A segment is one connection of one drone: a folder with stream.ts (the MPEG-TS as it
arrived), index.jsonl ({"o": offset, "n": bytes, "t": receive time} per chunk, which replays pace on), truth.jsonl
({"kind", "t", "rec"}) and its manifest.json. A mission recording is one live world: recordings/<id>/manifest.json
lists its drones, and each drone's segments are in <id>/<drone>/<NNN>/ (a new one each time its uplink connected
again, since a new connection is a new MPEG-TS stream whose timestamps start over). An imported stream is a
recording of one drone with one segment, in <id>/drone/000/."""

from __future__ import annotations

import json
import logging
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

import av

from blade_common import klv

log = logging.getLogger("sessions.recording")
IMPORT_SEGMENT = "drone/000"


def scan_ts(ts: Path) -> dict:
    """Reads a .ts without decoding it. Returns its frame range, image size, scene, map, mission, drone, fps and
    duration, and under "_pts_index" each video packet's (byte offset, s from the first)."""
    info: dict = {
        "frames": 0,
        "frame_first": None,
        "frame_last": None,
        "image": None,
        "scene": None,
        "map": None,
        "mission": None,
        "seed": None,
        "drone": None,
    }
    index, pts0, pts_last = [], None, None
    with av.open(str(ts)) as c:
        v = next((s for s in c.streams if s.type == "video"), None)
        if v is None:
            raise ValueError(f"{ts}: no video stream")
        info["codec"] = v.codec_context.name
        for pkt in c.demux():
            if pkt.pts is None:
                continue
            if pkt.stream.type == "data" and pkt.size:
                tel = klv.decode_tel(bytes(pkt))
                if tel:
                    info["frame_first"] = info["frame_first"] if info["frame_first"] is not None else tel["frame"]
                    info["frame_last"] = tel["frame"]
                    info["image"] = info["image"] or tel.get("image")
                    info["scene"] = info["scene"] or tel.get("scene")
                    info["map"] = info["map"] or tel["map"]
                    info["mission"] = info["mission"] or tel.get("mission")  # stills have none
                    info["seed"] = info["seed"] if info["seed"] is not None else tel.get("seed")
                    info["drone"] = info["drone"] or tel.get("drone")
            elif pkt.stream.index == v.index:
                info["frames"] += 1
                pts0 = pkt.pts if pts0 is None else pts0
                pts_last = pkt.pts
                if pkt.pos is not None and pkt.pos >= 0:
                    index.append((pkt.pos, (pkt.pts - pts0) / 90000.0))
    dur = (pts_last - pts0) / 90000.0 if pts0 is not None and pts_last is not None else 0.0
    info["duration_s"] = round(dur, 3)
    info["fps"] = round((info["frames"] - 1) / dur, 2) if dur > 0 else None
    info["_pts_index"] = index
    return info


def _pes_key(pkt: bytes) -> bytes | None:
    """Returns the KLV key (the first 16 payload bytes) of a TS packet that starts a PES, or None for another one."""
    i = 4 + (1 + pkt[4] if pkt[3] & 0x20 else 0)  # skip the adaptation field
    if pkt[i : i + 3] != b"\x00\x00\x01":
        return None
    i += 9 + pkt[i + 8]  # skip the PES header
    return pkt[i : i + 16]


def frame_ends(ts: Path) -> list[int]:
    """Returns the byte offset where each frame of a .ts is complete: after its pad packet (the uplink writes tel,
    video, pad per frame)."""
    with av.open(str(ts)) as c:
        pids = [s.id for s in c.streams if s.type == "data"]
    if not pids:
        raise ValueError(f"{ts}: no telemetry stream")
    pid = pids[0]
    ends: list[int] = []
    key, last = None, 0
    with open(ts, "rb") as f:
        off = 0
        while True:
            pkt = f.read(188)
            if len(pkt) < 188:
                break
            if pkt[0] == 0x47 and ((pkt[1] & 0x1F) << 8 | pkt[2]) == pid:
                if pkt[1] & 0x40:  # a new PES: the previous one ended at last
                    if key == klv.PAD_KEY:
                        ends.append(last)
                    key = _pes_key(pkt)
                last = off + 188
            off += 188
    if key == klv.PAD_KEY:
        ends.append(last)
    return ends


def write_index_from_pts(rec_dir: Path, index: list[tuple[int, float]], size: int) -> None:
    """Writes index.jsonl for an imported stream: one chunk per video packet, timed by its PTS."""
    with open(rec_dir / "index.jsonl", "w") as f:
        offs = [0] + [o for o, _ in index[1:]] + [size]
        times = [t for _, t in index] or [0.0]
        for k in range(len(offs) - 1):
            f.write(json.dumps({"o": offs[k], "n": offs[k + 1] - offs[k], "t": times[min(k, len(times) - 1)]}) + "\n")


def finalize(rec_dir: Path, extra: dict | None = None) -> dict:
    """Writes (or rewrites) a segment's manifest.json from what is in its folder, adding extra. Returns it."""
    ts = rec_dir / "stream.ts"
    info = scan_ts(ts)
    pts_index = info.pop("_pts_index")
    if not (rec_dir / "index.jsonl").exists():
        write_index_from_pts(rec_dir, pts_index, ts.stat().st_size)
    m = rec_dir / "manifest.json"
    old = json.loads(m.read_text()) if m.exists() else {}
    manifest = {
        "id": rec_dir.name,
        **old,
        **(extra or {}),
        **info,
        "drone": old.get("drone") or info["drone"],  # live: the name ingest gave it (uav1-2 if uav1 was taken)
        "bytes": ts.stat().st_size,
        "has_truth": (rec_dir / "truth.jsonl").exists(),
        "finalized": time.time(),
    }
    m.write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


@dataclass
class _Segment:
    drone: str
    folder: Path
    manifest: dict
    first_t: float  # receive time of its first chunk, epoch s
    last_t: float


def finalize_mission(mission_dir: Path, extra: dict | None = None) -> dict | None:
    """Finalizes every segment of a mission recording and writes its manifest: each drone with where it and each of
    its segments start on the mission's timeline (s from its first chunk). Segments with no playable video are
    removed (a scrap under 1 MB) or left out. Returns the manifest, or None (and the folder removed) when nothing
    playable is left."""
    segs: list[_Segment] = []
    for d in sorted(p.parent for p in mission_dir.glob("*/*/stream.ts")):
        size = (d / "stream.ts").stat().st_size
        try:
            m = finalize(d, {"recording": False})
            idx = load_index(d)
        except Exception as e:
            if size < 1 << 20:
                log.info("%s: %d bytes and no playable video, removed", d, size)
                shutil.rmtree(d, ignore_errors=True)
            else:
                log.warning("%s: could not finalize (%s), left out", d, e)
            continue
        if idx:
            segs.append(_Segment(m.get("drone") or d.parent.name, d, m, idx[0]["t"], idx[-1]["t"]))
    m_path = mission_dir / "manifest.json"
    old = json.loads(m_path.read_text()) if m_path.exists() else {}
    if not segs:
        log.info("%s: nothing playable, removed", mission_dir)
        shutil.rmtree(mission_dir, ignore_errors=True)
        return None
    t0 = min(s.first_t for s in segs)
    drones: dict[str, dict] = {}
    for s in segs:
        dr = drones.setdefault(s.drone, {"name": s.drone, "start_s": round(s.first_t - t0, 3), "segments": []})
        dr["segments"].append(
            {
                "dir": s.folder.relative_to(mission_dir).as_posix(),
                "start_s": round(s.first_t - t0, 3),
                "duration_s": round(s.last_t - s.first_t, 3),
                "frames": s.manifest.get("frames", 0),
            }
        )
    first_m, end = segs[0].manifest, max(s.last_t for s in segs)
    manifest = {
        **old,
        **(extra or {}),
        "id": mission_dir.name,
        "recording": False,
        "map": old.get("map") or first_m.get("map"),
        "mission": old.get("mission") or first_m.get("mission"),
        "scene": first_m.get("scene"),
        "started": t0,
        "ended": end,
        "duration_s": round(end - t0, 3),
        "frames": sum(s.manifest.get("frames", 0) for s in segs),
        "bytes": sum(s.manifest.get("bytes", 0) for s in segs),
        "has_truth": any(s.manifest.get("has_truth") for s in segs),
        "drones": list(drones.values()),
        "finalized": time.time(),
    }
    m_path.write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def _jsonl(p: Path) -> list[dict]:
    with open(p) as f:
        return [json.loads(line) for line in f if line.strip()]


def load_index(rec_dir: Path) -> list[dict]:
    """Returns a segment's chunks: {o: byte offset, n: bytes, t: receive time}."""
    return _jsonl(rec_dir / "index.jsonl")


def load_truth(rec_dir: Path) -> list[dict]:
    """Returns a segment's sim truth records ({kind, t, rec}), none when it has no truth.jsonl."""
    p = rec_dir / "truth.jsonl"
    return _jsonl(p) if p.exists() else []


def list_recordings(root: Path) -> list[dict]:
    """Returns the manifest of every recording in root, except broken ones."""
    out = []
    for d in sorted(root.iterdir() if root.exists() else []):
        m = d / "manifest.json"
        if d.is_dir() and m.exists():
            try:
                rec = json.loads(m.read_text())
                if not rec.get("broken"):  # its finalizing failed: nothing to replay
                    out.append(rec)
            except ValueError:
                log.warning("%s: unreadable manifest", m)
    return out
