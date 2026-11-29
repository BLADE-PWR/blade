import asyncio
import contextlib
import json
import math
import time
import types

import numpy as np
import pytest
from conftest import frame_image, look_at_tel, write_map

from blade_common.contracts import Envelope
from blade_detector.oracle import Oracle
from blade_geometry import Camera, MapPackage
from blade_georef.project import project_frame
from blade_ingest.main import frame_ts
from blade_ingest.source import Source
from blade_sessions.recording import finalize, load_index
from blade_uplink.encoder import TsWriter
from blade_world.main import World


@pytest.fixture(scope="module")
def map_dir(tmp_path_factory):
    n = 256
    yy, xx = np.mgrid[0:n, 0:n]
    return write_map(tmp_path_factory.mktemp("maps") / "tiny", 80 + 20 * np.sin(xx / 15.0) * np.cos(yy / 21.0))


@pytest.fixture(scope="module")
def pkg(map_dir):
    return MapPackage.load(map_dir)


CENTRE = (960.0, 960.0)


class BytesSink:
    def __init__(self):
        self.data = bytearray()

    def write(self, b):
        self.data += bytes(b)
        return len(b)

    def flush(self):
        pass

    def close(self):
        pass


@pytest.fixture(scope="module")
def ts_bytes(pkg):
    sink = BytesSink()
    w = TsWriter(sink, "t-uav1", 640, 360, fps=30, bitrate="2M", encoder="libx264")
    t0 = time.time()
    for k in range(45):
        t = k / 30
        tel = dict(
            look_at_tel(pkg.terrain, CENTRE, 1000 + k, bearing_deg=k),
            drone="t-uav1",
            mission="t-mission",
            t_capture=t0 + t,
        )
        w.write(frame_image(k), tel, t0 + t)
    w.close()
    return bytes(sink.data)


def test_ingest_pairs_every_frame(ts_bytes):
    got = []
    src = Source(key="test", kind="replay", jpeg_w=320, jpeg_h=180, on_frame=got.append)
    for i in range(0, len(ts_bytes), 1316):
        src.feed(ts_bytes[i : i + 1316], block=True)
    src.close()
    assert src.done.wait(20)
    frames = [p.tel["frame"] for p in got]
    assert frames == list(range(1000, 1045))
    assert got[0].sid == "t-uav1" and got[0].jpeg[:2] == b"\xff\xd8"
    assert src.unpaired == 0


def test_replay_frames_carry_their_recording_time():
    tel = {"frame": 7, "t_capture": 1000.25}
    replay = frame_ts("replay", tel, 5000.0, 5000.01)
    assert replay == {"capture": 5000.0, "ingest": [5000.0, 5000.01], "media": 1000.25}  # latency from the arrival
    live = frame_ts("live", tel, 5000.0, 5000.01)
    assert live["capture"] == 1000.25 and "media" not in live  # live streams stay on the wall clock
    assert frame_ts("replay", {"frame": 7}, 5000.0, 5000.01)["media"] == 5000.0  # stills: their arrival


def test_recording_scan_builds_index(tmp_path, ts_bytes):
    (tmp_path / "stream.ts").write_bytes(ts_bytes)
    m = finalize(tmp_path)
    assert m["frames"] == 45 and m["frame_first"] == 1000 and m["frame_last"] == 1044
    assert m["drone"] == "t-uav1" and m["mission"] == "t-mission" and m["image"] == {"w": 640, "h": 360}
    idx = load_index(tmp_path)
    assert sum(e["n"] for e in idx) == len(ts_bytes)
    assert idx[-1]["t"] == pytest.approx(44 / 30, abs=0.01)


def test_georef_hits_known_point(pkg):
    tel = look_at_tel(pkg.terrain, CENTRE, 1, bearing_deg=30)
    cam = Camera(tel)
    x, y = CENTRE[0] + 25.0, CENTRE[1] - 40.0
    target = np.array([x, y, float(pkg.terrain.height(x, y))])
    u, v = cam.project(target[None])[0]
    # soldier: bottom-centre on the terrain; tank: box centre at half its height above the terrain
    uc, vc = cam.project((target + [0, 0, 1.3])[None])[0]
    geo = project_frame(
        pkg.terrain,
        tel,
        [
            {"tid": 1, "cls": "soldier_standing", "grp": "soldier", "conf": 0.9, "box": [u - 5, v - 10, u + 5, v]},
            {"tid": 2, "cls": "tank", "grp": "tank", "conf": 0.9, "box": [uc - 20, vc - 8, uc + 20, vc + 8]},
        ],
    )
    for p in geo["pts"]:
        assert np.allclose(p["xyz"][:2], target[:2], atol=0.1)
    assert geo["range_check_m"] < 0.5 and all(geo["footprint"])


def test_oracle_box_contains_object(pkg):
    o = Oracle()
    objs = []  # (id, cls, stance, ground point)
    for k, (dx, dy) in enumerate([(0, 0), (-30, 20), (40, -10), (15, 35)]):
        x, y = CENTRE[0] + dx, CENTRE[1] + dy
        cls, stance = ("tank", "") if k == 3 else ("soldier", ["STAND", "CROUCH", "PRONE"][k % 3])
        objs.append((k + 1, cls, stance, [x, y, float(pkg.terrain.height(x, y))]))
        half = [1.8, 3.5, 1.3] if cls == "tank" else [0.3, 0.3, 0.9]
        o.on_spawn("s", {"id": k + 1, "cls": cls, "bbox_min": [-v for v in half], "bbox_max": half})
    o.on_truth(
        "s",
        {
            "frame": 5,
            "objs": [{"id": i, "cls": c, "pos_asl": p, "dir_deg": 30.0, "stance": st} for i, c, st, p in objs],
        },
    )
    tel = look_at_tel(pkg.terrain, CENTRE, 6)
    dets = o.detect("s", tel)
    assert len(dets) == len(objs)
    assert {d["grp"] for d in dets} == {"soldier", "tank"}
    cam = Camera(tel)
    by_id = {i: p for i, _, _, p in objs}
    for d in dets:
        u, v = cam.project(np.array([by_id[d["tid"]]]))[0]
        x1, y1, x2, y2 = d["box"]
        assert x1 - 1 <= u <= x2 + 1 and y1 - 1 <= v <= y2 + 1


def test_world_passthrough_and_expiry(monkeypatch):
    w = World("w", confirm_n=1)
    pts = [
        {"tid": 3, "cls": "soldier_prone", "grp": "soldier", "conf": 0.8, "xyz": [10.0, 20.0, 5.0], "sigma_m": 2.0},
        {"tid": None, "cls": "tank", "grp": "tank", "conf": 0.3, "xyz": [1.0, 1.0, 1.0]},
        {"tid": 9, "cls": "explosion", "grp": "explosion", "conf": 0.7, "xyz": [5.0, 5.0, 1.0]},
    ]
    changed, events = w.observe("s1", pts, 100.0)
    assert [o.oid for o in changed] == ["w-0001"] and changed[0].model().pose == "prone"
    assert events[0]["kind"] == "explosion"
    changed, _ = w.observe("s1", [dict(pts[0], xyz=[11.0, 21.0, 5.0])], 101.0)
    assert changed[0].oid == "w-0001" and changed[0].n == 2
    stale, expired = w.sweep(105.0)
    assert stale[0].state == "stale" and not expired
    _, expired = w.sweep(200.0)
    assert not expired and w.objects["w-0001"].state == "stale"  # remembered for re-acquisition
    _, expired = w.sweep(101.0 + 601.0)
    assert expired == ["w-0001"] and not w.objects


def test_stills_import(tmp_path, pkg):
    from PIL import Image

    from blade_sessions.recording import load_truth
    from blade_sessions.stills import main as import_stills

    ds = tmp_path / "dataset"
    (ds / "meta").mkdir(parents=True)
    (ds / "images" / "val").mkdir(parents=True)
    for k in range(3):
        tel = look_at_tel(pkg.terrain, CENTRE, 500 + k, bearing_deg=40 * k)
        img = frame_image(k)
        Image.fromarray(img).save(ds / "images" / "val" / f"p{k}.png")
        c = tel["camera"]
        (ds / "meta" / f"p{k}.json").write_text(
            json.dumps(
                {
                    "image": f"images/val/p{k}.png",
                    "width": 640,
                    "height": 360,
                    "session": "s1",
                    "frame": 500 + k,
                    "camera": {
                        "pos_asl": c["pos_asl"],
                        "right_axis": c["right"],
                        "up_axis": c["up"],
                        "forward_axis": c["forward"],
                        "hfov_deg": c["hfov_deg"],
                        "vfov_deg": c["vfov_deg"],
                    },
                    "laser_rangefinder": {"range": tel["laser_range_m"]},
                    "objects": [
                        {"type": "soldier", "object_id": 3, "stance": "prone", "ground_pos_asl": [1.0, 2.0, 3.0]}
                    ],
                }
            )
        )
    out = tmp_path / "rec"
    assert import_stills([str(ds), "--out", str(out), "--split", "val", "--map", "tiny"]) == 0
    m = json.loads((out / "manifest.json").read_text())
    assert m["frames"] == 3 and m["source"] == "stills" and m["map"] == "tiny"
    assert [(d["name"], [s["dir"] for s in d["segments"]]) for d in m["drones"]] == [("stills", ["drone/000"])]
    kinds = [r["kind"] for r in load_truth(out / "drone" / "000")]
    assert kinds == ["spawn", "truth", "truth", "truth"]


def test_size_filter_drops_boxes_too_big_on_the_ground():
    from blade_detector.ground import metres_per_px, too_big

    flat = types.SimpleNamespace(height=lambda x, y: 0.0)
    tel = look_at_tel(flat, (0.0, 0.0), 0)
    px_per_m = 1 / (Camera(tel).ifov_rad() * tel["laser_range_m"])
    box = np.array([[320 - 2 * px_per_m, 170, 320 + 2 * px_per_m, 180]])  # 4 m wide, bottom on the aim point
    assert 1 / metres_per_px(tel, box)[0] == pytest.approx(px_per_m, rel=0.02)
    tall = np.array([[318, 180 - 4 * px_per_m, 322, 180]])  # 4 m tall, narrow
    max_m = np.array([3.0, 20.0])
    two = np.repeat(box, 2, 0), np.array([0.9, 0.9]), np.array([0, 1])
    assert too_big(max_m, tel, two[0], *two[1:], 1.0, 1.0).tolist() == [True, False]
    assert too_big(max_m, tel, tall, np.array([0.9]), np.array([0]), 1.0, 1.0).tolist() == [True]
    assert not too_big(max_m, dict(tel, laser_range_m=None), box, np.array([0.9]), np.array([0]), 1.0, 1.0).any()
    # most confident boxes too big: the telemetry is wrong, not the boxes
    many = np.repeat(box, 4, 0), np.full(4, 0.9), np.zeros(4, int)
    assert not too_big(max_m, tel, *many, 1.0, 1.0).any()


def test_ground_size_holds_at_the_frame_edge():
    from blade_detector.ground import metres_per_px

    flat = types.SimpleNamespace(height=lambda x, y: 0.0)
    tel = look_at_tel(flat, (0.0, 0.0), 0, hfov=40.0)
    cam = Camera(tel)
    d = cam.rays(600, 300)[0]
    ground = cam.pos + d * (-cam.pos[2] / d[2])  # flat ground at z 0, through the aim point
    (u0, _), (u1, v) = cam.project(
        np.array([ground - 2 * cam.right, ground + 2 * cam.right])
    )  # 4 m across, near the edge
    box = np.array([[u0, v - 5, u1, v]])
    assert (u1 - u0) * metres_per_px(tel, box)[0] == pytest.approx(4.0, rel=0.01)


def test_auto_imgsz_brings_small_objects_to_min_px():
    from blade_detector.ground import auto_imgsz

    flat = types.SimpleNamespace(height=lambda x, y: 0.0)
    tel = look_at_tel(flat, (0.0, 0.0), 0, w=1280, h=720, hfov=34.0, dist_m=300.0, alt_m=120.0)
    auto = {"max": 2304, "object_m": 7.0, "min_px": 60}
    px_per_m = 1 / (Camera(tel).ifov_rad() * tel["laser_range_m"])
    size = auto_imgsz(1280, auto, tel, 1280, 720)
    assert size % 128 == 0 and 7 * px_per_m * size / 1280 >= 60 > 7 * px_per_m * (size - 128) / 1280
    assert auto_imgsz(1280, dict(auto, max=1536), tel, 1280, 720) == 1536
    assert auto_imgsz(1280, auto, dict(tel, camera=dict(tel["camera"], hfov_deg=5.0)), 1280, 720) == 1280
    assert auto_imgsz(1536, {}, tel, 1280, 720) == 1536
    assert auto_imgsz(1280, auto, dict(tel, laser_range_m=float("nan")), 1280, 720) == 1280


def test_px_on_target_follows_zoom_and_range():
    from blade_detector.ground import px_on_target

    flat = types.SimpleNamespace(height=lambda x, y: 0.0)
    tel = look_at_tel(flat, (0.0, 0.0), 0, w=1280, h=720, hfov=34.0, dist_m=300.0, alt_m=120.0)
    px = px_on_target(tel, 1.8, 1280, 1280, 720)
    px_per_m = 1 / (Camera(tel).ifov_rad() * tel["laser_range_m"])
    assert px == pytest.approx(1.8 * px_per_m)
    assert px_on_target(tel, 1.8, 1920, 1280, 720) == pytest.approx(1.5 * px)  # the model input scales it
    assert px_on_target(tel, 1.8, 1280, 640, 360) == pytest.approx(px)  # the stream's resolution does not
    zoomed = dict(tel, camera=dict(tel["camera"], hfov_deg=17.0))
    assert px_on_target(zoomed, 1.8, 1280, 1280, 720) > 1.9 * px
    assert px_on_target(dict(tel, laser_range_m=2 * tel["laser_range_m"]), 1.8, 1280, 1280, 720) == pytest.approx(
        px / 2
    )
    assert math.isnan(px_on_target(dict(tel, laser_range_m=None), 1.8, 1280, 1280, 720))


def test_rendezvous_is_stable():
    from blade_detector.cluster import rendezvous

    sids = [f"s{k}" for k in range(40)]
    two = {s: rendezvous(s, ["a", "b"]) for s in sids}
    three = {s: rendezvous(s, ["a", "b", "c"]) for s in sids}
    assert set(two.values()) == {"a", "b"}
    moved = [s for s in sids if two[s] != three[s]]
    assert all(three[s] == "c" for s in moved)  # adding a replica only takes streams, never shuffles


async def test_stream_threshold_defaults_to_the_model_and_can_be_set(monkeypatch):
    from pydantic import ValidationError

    from blade_detector import main as det
    from blade_detector.cluster import Cluster

    monkeypatch.setattr(det.svc, "cluster", Cluster("one"))
    monkeypatch.setattr(det.svc, "packages", {det.AUTO_MODELS[0]: types.SimpleNamespace(conf_track=0.1)})
    assert (await det.get_conf("s1"))["conf"] == 0.1
    await det.set_conf("s1", det.StreamConf(conf=0.0))
    assert (await det.get_conf("s1"))["conf"] == 0.0
    assert (await det.get_conf("s2"))["conf"] == 0.1
    with pytest.raises(ValidationError):
        det.StreamConf(conf=1.5)
    await det.set_model("s1", det.StreamModel(model=det.AUTO_MODELS[0]))
    assert (await det.get_conf("s1"))["conf"] == 0.1


async def test_model_switch_does_not_reuse_track_ids(monkeypatch):
    import cv2
    import yaml
    from ultralytics.utils.checks import check_yaml

    from blade_detector import main as det
    from blade_detector.cluster import Cluster

    args = dict(yaml.safe_load(open(check_yaml("botsort.yaml"))), gmc_method="none", with_reid=False)
    pkg = {
        m: types.SimpleNamespace(
            id=m,
            imgsz=640,
            auto_imgsz={},
            conf_track=0.1,
            conf_detect=0.5,
            classes=["soldier"],
            group_of=["soldier"],
            max_m=np.array([np.inf]),
            tracker_args=types.SimpleNamespace(**args),
        )
        for m in ("a@1", "b@1")
    }
    boxes = (
        np.array([[10, 10, 50, 90], [200, 10, 240, 90]], np.float32),
        np.array([0.9, 0.9], np.float32),
        np.array([0, 0]),
    )
    monkeypatch.setattr(det, "detect_batch", lambda p, imgs, conf, imgsz: [boxes] * len(imgs))
    monkeypatch.setattr(det, "too_big", lambda *a: np.zeros(2, bool))
    monkeypatch.setattr(det.svc, "cluster", Cluster("one"))
    monkeypatch.setattr(det.svc, "packages", pkg)
    monkeypatch.setattr(det.svc, "trackers", {})
    monkeypatch.setattr(det.svc, "top_tid", {})
    jpeg = cv2.imencode(".jpg", np.zeros((480, 640, 3), np.uint8))[1].tobytes()
    tel = look_at_tel(types.SimpleNamespace(height=lambda x, y: 0.0), (0, 0), 1, w=640, h=480)
    env = Envelope(sid="s1", wid="w", data={"tel": tel})

    def tids(model):
        (out,) = det.svc.process(model, [det.Frame("s1", env, jpeg, 0.0)])
        return {d["tid"] for d in out.data["dets"]} - {None}

    await det.set_model("s1", det.StreamModel(model="a@1"))
    before = set().union(*(tids("a@1") for _ in range(3)))
    await det.set_model("s1", det.StreamModel(model="b@1"))
    after = set().union(*(tids("b@1") for _ in range(3)))
    assert before and after and min(after) > max(before)  # the world would glue a reused id to an old object


class _Msg:
    def __init__(self, subject, data, t, wid="w-1", drone="uav1", src="udp:a"):
        self.subject, self.data = subject, data
        self.headers = {"t": str(t), "wid": wid, "drone": drone, "mission": "m1", "map": "tiny", "src": src}


async def test_recorder_takes_no_new_recording_while_closing(tmp_path, ts_bytes):
    from blade_sessions.recorder import Recorder

    rec = Recorder(tmp_path, record_all=True)
    await rec.on_raw(_Msg("raw.s1", ts_bytes, 1.0))
    assert list(rec.missions) == ["w-1"]
    await rec.close()  # finalizes w-1
    await rec.on_raw(_Msg("raw.s1", ts_bytes[-4096:], 2.0))  # ingest's tail arrives after the close
    assert rec.missions == {}
    dirs = [d for d in tmp_path.iterdir() if d.is_dir()]
    assert len(dirs) == 1 and not json.loads((dirs[0] / "manifest.json").read_text())["recording"]


def test_recover_removes_scraps_and_finalizes_real_streams(tmp_path, ts_bytes):
    from blade_sessions.recorder import Recorder

    for name, data in (("scrap", b"x" * 4096), ("crashed", ts_bytes), ("done", ts_bytes)):
        d = tmp_path / name
        (d / "uav1" / "000").mkdir(parents=True)
        (d / "uav1" / "000" / "stream.ts").write_bytes(data)
        (d / "manifest.json").write_text(json.dumps({"id": name, "recording": name != "done"}))
    assert sorted(Recorder(tmp_path, record_all=True).recover()) == ["crashed", "scrap"]
    assert not (tmp_path / "scrap").exists()  # nothing playable in it
    m = json.loads((tmp_path / "crashed" / "manifest.json").read_text())
    assert m["recording"] is False and m["recovered"] and m["frames"] > 0 and m["drones"][0]["name"] == "t-uav1"
    assert json.loads((tmp_path / "done" / "manifest.json").read_text()) == {"id": "done", "recording": False}


class FakeNats:
    def __init__(self):
        self.sent = []

    async def publish(self, subject, data, headers=None):
        self.sent.append((subject, json.loads(data)))


class GeoMsg:
    def __init__(self, env):
        self.data, self.headers = env.model_dump_json().encode(), None


def world_service(monkeypatch):
    from blade_world import main as wm

    nc = FakeNats()
    for name, value in (("state", {"nc": nc}), ("worlds", {}), ("clocks", {}), ("swept", {}), ("maps", {})):
        monkeypatch.setattr(wm, name, value)
    return wm, nc


def tank_geo(k, media=None):
    ts = {"capture": time.time()} | ({"media": media} if media is not None else {})
    pts = [{"tid": 1, "cls": "tank", "grp": "tank", "conf": 0.9, "xyz": [500.0, 500.0, 5.0], "sigma_m": 1.0}]
    return GeoMsg(Envelope(sid="rp", wid="w1", frame=k, ts=ts, data={"pts": pts, "map": "tiny"}))


async def test_paused_replay_does_not_age_the_world(monkeypatch):
    wm, nc = world_service(monkeypatch)
    for k in range(30):
        await wm.on_geo(tank_geo(k, media=500 + k / 10))
    t_end = nc.sent[-1][1]["data"]["t"]
    await wm.sweep_once(time.time() + 120)  # paused for two minutes
    _, beat = nc.sent[-1]
    assert beat["data"]["t"] == t_end and not beat["data"].get("objects")  # nothing went stale
    sent = len(nc.sent)
    await wm.sweep_once(time.time() + 240)
    assert len(nc.sent) == sent  # the clock stands still: nothing to publish


async def test_live_world_ages_and_beats(monkeypatch):
    wm, nc = world_service(monkeypatch)
    for k in range(30):
        await wm.on_geo(tank_geo(k))
    await wm.sweep_once(time.time() + 4)  # the drone stopped sending
    _, beat = nc.sent[-1]
    assert [o["state"] for o in beat["data"]["objects"]] == ["stale"] and beat["data"]["t"] > time.time() + 3


def test_ingest_gives_live_drones_ids_and_a_replay_keeps_its_own(monkeypatch, pkg):
    from blade_ingest import main as im
    from blade_ingest.source import Paired, PipeReader

    ing, sent = im.Ingest(), []
    monkeypatch.setattr(im, "publish", lambda nc, subject, env, blob=None: sent.append((env.sid, env.wid, env.data)))
    monkeypatch.setattr(ing, "_schedule", lambda coro: coro and coro.close())  # announce: not run here
    ing.nc = None  # no NATS: publish is faked
    tel = dict(look_at_tel(pkg.terrain, CENTRE, 1), drone="uav1", mission="m1", t_capture=time.time())
    live = ing.new_source("udp:10.0.0.5:5000", "live")
    replay = Source(key="push:rp", kind="replay", sid_override="rp-1", wid="rw-1", pipe=PipeReader(4))
    for src in (live, replay):
        ing.on_frame(src, Paired("?", dict(tel), b"", (320, 180), time.time(), time.time()))
    (sid, wid, data), (rsid, rwid, rdata) = sent
    assert sid.startswith("d-") and wid.startswith("w-") and (sid, wid) == (live.sid, live.wid)
    assert data["tel"]["drone"] == "uav1" and data["tel"]["mission"] == "m1"
    assert (rsid, rwid) == ("rp-1", "rw-1") and rdata["tel"]["drone"] == "uav1"  # its ids, the recorded names
    assert ing.worlds.truth_ids("m1", "uav1", "10.0.0.5") == (wid, sid)
    for src in (live, replay):
        src.close()


def test_one_world_per_mission_and_map():
    from blade_ingest.worlds import Worlds

    ws = Worlds(alive=lambda key: True)
    a = ws.join_live("m1", "altis", "uav1", "udp:a")
    b = ws.join_live("m1", "altis", "uav2", "udp:b")
    c = ws.join_live("m1", "stratis", "uav3", "udp:c")
    d = ws.join_live("m2", "altis", "uav1", "udp:d")
    assert a.world is b.world and a.sid != b.sid  # same mission and map: one picture
    assert c.world is not a.world and d.world is not a.world  # another map, another mission: their own
    assert d.name == "uav1" and d.sid != a.sid  # a name is per world: uav1 of m2 is not uav1 of m1
    assert a.changed and b.changed and not ws.join_live("m1", "altis", "uav1", "udp:a").changed
    assert sorted(w["map"] for w in ws.of_mission("m1")) == ["altis", "stratis"]  # what a new viewer is told
    assert [w["drones"] for w in ws.of_mission("m2")] == [{d.sid: "uav1"}]


def test_a_name_already_flying_gets_a_suffix_and_a_reconnect_keeps_its_id():
    from blade_ingest.worlds import Worlds

    connected = {"udp:a", "udp:b"}
    ws = Worlds(alive=lambda key: key in connected)
    first = ws.join_live("m1", "altis", "uav1", "udp:a")
    second = ws.join_live("m1", "altis", "uav1", "udp:b")  # another uplink, same --drone
    assert second.name == "uav1-2" and second.sid != first.sid and second.world is first.world
    assert ws.join_live("m1", "altis", "uav1", "udp:c").name == "uav1-3"
    connected.discard("udp:a")  # the first uplink went away and came back on a new port
    back = ws.join_live("m1", "altis", "uav1", "udp:a2")
    assert back.sid == first.sid and back.name == "uav1"
    assert ws.truth_ids("m1", "uav1", "") in {(first.world.wid, first.sid), (first.world.wid, second.sid)}


def test_a_drone_that_changes_maps_frees_its_name_and_takes_its_truth_along():
    from blade_ingest.worlds import Worlds

    ws = Worlds(alive=lambda key: True)
    old = ws.join_live("m1", "altis", "uav1", "udp:a")
    ws.leave(old.world.wid, old.sid)
    new = ws.join_live("m1", "stratis", "uav1", "udp:a")
    assert new.world is not old.world
    assert ws.join_live("m1", "altis", "uav1", "udp:b").sid == old.sid  # not renamed: nobody flies it there now
    ws.leave(new.world.wid, new.sid)
    assert ws.truth_ids("m1", "uav1", "") is not None


async def test_session_nobody_watches_is_deleted():
    from blade_gateway.sessions import Orchestrator, ReplaySpec, SessionSpec

    orch = Orchestrator({"sessions": "http://127.0.0.1:9"})  # nothing listens: stopping the replay just fails
    s = orch.create(SessionSpec(replays=[ReplaySpec(recording="r", wid="rw", sids={"uav1": "rp"})]))
    await orch.reap(100.0, 30.0)
    orch.viewers[s.id] += 1  # a tab opens it
    await orch.reap(200.0, 30.0)
    assert s.id in orch.sessions
    orch.viewers[s.id] -= 1  # the tab closes
    await orch.reap(201.0, 30.0)
    await orch.reap(230.0, 30.0)
    assert s.id in orch.sessions  # 29 s without a viewer
    await orch.reap(231.0, 30.0)
    assert s.id not in orch.sessions and s.id not in orch.viewers


async def test_session_is_paused_when_nobody_watches_and_stays_paused(monkeypatch):
    from blade_gateway.sessions import Orchestrator, ReplaySpec, SessionSpec

    orch = Orchestrator({"sessions": "http://sessions"})
    paused = {"rw": False}  # the sessions service's replays, by world

    async def call(client, s, method, svc, path, ok404=False, **kw):
        paused[path.rsplit("/", 1)[1]] = kw["json"]["paused"]

    monkeypatch.setattr(orch, "_call", call)
    s = orch.create(SessionSpec(replays=[ReplaySpec(recording="r", wid="rw", sids={"uav1": "rp"})]))
    orch.viewers[s.id] += 2  # two tabs
    await orch.unwatched(s)
    assert not paused["rw"]  # one tab still watches
    await orch.unwatched(s)
    assert paused["rw"]  # nobody: paused
    orch.viewers[s.id] += 1  # a tab opens it again
    assert paused["rw"]  # still paused: whoever opened it presses play


def track_dir(d, n, t0=100.0, dt=0.1):
    """A recording folder whose chunk k is the single byte k, at t0 + k * dt."""
    d.mkdir(parents=True, exist_ok=True)
    (d / "stream.ts").write_bytes(bytes(range(n)))
    (d / "index.jsonl").write_text("".join(json.dumps({"o": k, "n": 1, "t": t0 + k * dt}) + "\n" for k in range(n)))
    return d


def replay_of(*tracks, **kw):
    """A replay of tracks (folder, start on the timeline) that is driven by hand: no pushes, no truth sent."""
    from blade_sessions.replay import Replay, Track, TrackSpec

    ts = [Track(TrackSpec(f"uav{k}", d, start), f"rp-{k}", send_truth=False) for k, (d, start) in enumerate(tracks)]
    r = Replay(recording="rec", wid="rw", tracks=ts, ingest_url="http://unused", truth_addr=("127.0.0.1", 9), **kw)
    return r, [t.body(r.clock, r._send_truth) for t in ts]


async def test_replay_speed_change_while_sending_replans_from_there(tmp_path):
    r, (body,) = replay_of((track_dir(tmp_path, 40), 0.0))
    for _ in range(11):  # 1.0 s of recording at x1
        await anext(body)
    r.patch(speed=0.5)  # arrives while the replay hands over a chunk, not while it waits
    t1 = time.monotonic()
    await anext(body)
    assert time.monotonic() - t1 < 0.25  # the 0.1 s left to the next chunk, now at x0.5; not 1.1 s of it
    t2 = time.monotonic()
    await anext(body)
    assert time.monotonic() - t2 == pytest.approx(0.2, abs=0.08)  # then 0.1 s of recording takes 0.2 s
    await body.aclose()
    r.patch(seek_s=2.5)
    assert r.info()["position_s"] == pytest.approx(2.5, abs=0.05)  # the reply to a seek shows where it goes
    r.patch(loop=True)
    assert r.info()["loop"] is True


async def test_replay_without_loop_waits_at_the_end_for_a_seek(tmp_path):
    n = 20
    r, (body,) = replay_of((track_dir(tmp_path, n), 0.0), speed=100.0)
    conductor = asyncio.ensure_future(r._conduct())
    assert [await anext(body) for _ in range(n)] == [bytes([k]) for k in range(n)]
    nxt = asyncio.ensure_future(anext(body))
    await asyncio.sleep(0.1)
    assert not nxt.done() and r.clock.paused and r.info()["state"] == "paused"  # at the end: waiting, not done
    r.patch(seek_s=1.0)
    assert await asyncio.wait_for(nxt, 2) == bytes([10]) and not r.clock.paused  # goes on from the seek and plays
    conductor.cancel()
    await body.aclose()


async def test_a_looping_replay_of_an_empty_recording_waits_instead_of_spinning(tmp_path):
    r, _ = replay_of((track_dir(tmp_path, 1), 0.0), loop=True)  # one chunk: 0 s long
    conductor = asyncio.ensure_future(r._conduct())
    await asyncio.sleep(0.05)  # never returns if the conductor spins
    assert r.loops == 0 and r.clock.paused
    conductor.cancel()


async def test_a_drone_that_joined_later_starts_later_and_both_follow_one_seek(tmp_path):
    r, (first, late) = replay_of((track_dir(tmp_path / "a", 30), 0.0), (track_dir(tmp_path / "b", 10), 1.0), speed=10.0)
    assert r.duration_s == pytest.approx(2.9)  # the longer of 2.9 s and 1.0 s + 0.9 s
    # paused at 0 while both open their files: at x10 a chunk lasts 10 ms, less than a slow first read takes
    r.patch(paused=True, seek_s=0)
    assert await asyncio.wait_for(anext(first), 1) == bytes([0])  # the first drone starts at once
    nxt = asyncio.ensure_future(anext(late))
    await asyncio.sleep(0.05)
    assert not nxt.done()  # the late drone joins at 1.0 s
    r.patch(paused=False)
    t0 = time.monotonic()
    assert await asyncio.wait_for(nxt, 1) == bytes([0])  # a slow start fails instead of hanging
    assert time.monotonic() - t0 == pytest.approx(0.1, abs=0.05)  # 1.0 s of timeline at x10: as late as live
    r.patch(seek_s=0.5)  # before the late drone joined
    assert await anext(first) == bytes([5])
    nxt = asyncio.ensure_future(anext(late))
    await asyncio.sleep(0.02)
    assert not nxt.done()  # it waits for 1.0 s again
    assert await asyncio.wait_for(nxt, 1) == bytes([0])
    for body in (first, late):
        await body.aclose()


async def test_next_frame_steps_the_drones_that_have_joined(tmp_path):
    r, (first, late) = replay_of((track_dir(tmp_path / "a", 30), 0.0), (track_dir(tmp_path / "b", 10), 1.0))
    first_track, late_track = r.tracks
    first_track.frames = list(range(1, 31))  # a frame ends after every byte
    late_track.frames = list(range(1, 11))
    assert await anext(first) == bytes([0])
    r.patch(step=2)  # paused, two frames on
    assert await asyncio.wait_for(anext(first), 1) == bytes([1, 2])
    nxt = asyncio.ensure_future(anext(late))
    await asyncio.sleep(0.05)
    assert not nxt.done() and r.clock.paused  # the late drone has not joined at 0.2 s: nothing to step
    nxt.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await nxt
    for body in (first, late):
        await body.aclose()


async def test_a_recording_still_being_written_cannot_be_replayed(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from blade_sessions import main as sm

    d = tmp_path / "open"
    seg = d / "uav1" / "000"
    seg.mkdir(parents=True)
    (seg / "stream.ts").write_bytes(b"x")
    (seg / "index.jsonl").write_text(json.dumps({"o": 0, "n": 1, "t": 100.0}) + "\n")
    drones = [{"name": "uav1", "start_s": 0.0, "segments": [{"dir": "uav1/000", "start_s": 0.0}]}]
    (d / "manifest.json").write_text(json.dumps({"id": "open", "recording": True, "drones": drones}))
    monkeypatch.setattr(sm, "ROOT", tmp_path)
    with pytest.raises(HTTPException) as e:
        await sm.start_replay(sm.ReplayReq(recording="open", wid="rw", sids={"open": "rp"}))
    assert e.value.status_code == 409 and "rw" not in sm.replays
    (d / "manifest.json").write_text(json.dumps({"id": "open", "recording": False, "drones": drones}))
    with pytest.raises(HTTPException) as e:
        await sm.start_replay(sm.ReplayReq(recording="open", wid="rw", sids={"uav9": "rp"}))
    assert e.value.status_code == 400 and "uav1" in e.value.detail  # every drone of it needs a stream id


class InfoMsg:
    def __init__(self, **world):
        info = {"mission": "m1", "map": "altis", "kind": "live", "started": 0.0, "drones": {}, **world}
        self.subject, self.headers = f"worlds.{info['wid']}", None
        self.data = Envelope(wid=info["wid"], data=info).model_dump_json().encode()


def test_an_idle_or_stopped_world_ends_and_the_next_drone_starts_a_new_one():
    from blade_ingest.worlds import Worlds

    ws = Worlds(alive=lambda key: True)
    a = ws.join_live("m1", "altis", "uav1", "udp:a")
    ws.join_live("m1", "stratis", "uav2", "udp:b")
    ws.seen(a.world.wid, time.time() - 700)  # altis: nothing for 700 s
    assert ws.idle(time.time(), 600, set(), 5) == [a.world.wid]
    ended = ws.end(a.world.wid)
    assert ended.ended and ws.end(a.world.wid) is None  # ends once
    assert [w["map"] for w in ws.of_mission("m1")] == ["stratis"]
    again = ws.join_live("m1", "altis", "uav1", "udp:a")
    assert again.world.wid != a.world.wid and again.sid != a.sid  # a new world, new ids
    assert again.world.previous == {again.sid: a.sid}  # its settings come from the old id


async def test_stop_mission_ends_its_worlds_and_its_drones_get_new_ids(monkeypatch, pkg):
    from blade_ingest import main as im
    from blade_ingest.source import Paired

    ing, sent = im.Ingest(), []
    monkeypatch.setattr(im, "svc", ing)

    async def publish(nc, subject, env, blob=None):
        sent.append((subject, env))

    monkeypatch.setattr(im, "publish", publish)
    monkeypatch.setattr(ing, "_schedule", lambda coro: coro and coro.close())
    ing.nc = None  # no NATS: publish is faked
    tel = dict(look_at_tel(pkg.terrain, CENTRE, 1), drone="uav1", mission="m1", t_capture=time.time())
    src = ing.new_source("udp:10.0.0.5:5000", "live")
    ing.on_frame(src, Paired("?", dict(tel), b"", (320, 180), time.time(), time.time()))
    old = (src.wid, src.sid)
    assert (await im.stop_mission("m1"))["ended"] == [old[0]]
    ((subject, env),) = [x for x in sent if x[0].startswith("worlds.")]
    assert subject == f"worlds.{old[0]}" and env.data["ended"] and env.data["drones"] == {old[1]: "uav1"}
    ing.on_frame(src, Paired("?", dict(tel), b"", (320, 180), time.time(), time.time()))  # still flying
    assert src.wid != old[0] and src.sid != old[1] and src.drone == "uav1"
    src.close()


async def test_world_service_drops_an_ended_world_and_ignores_its_late_geo(monkeypatch):
    wm, nc = world_service(monkeypatch)
    monkeypatch.setattr(wm, "ended", set())
    for k in range(10):
        await wm.on_geo(tank_geo(k))
    assert "w1" in wm.worlds
    await wm.on_world_info(InfoMsg(wid="w1", ended=time.time()))
    assert "w1" not in wm.worlds and "w1" not in wm.clocks
    await wm.on_geo(tank_geo(11))  # still on its way when the world ended
    assert "w1" not in wm.worlds
    await wm.on_world_info(InfoMsg(wid="w1", kind="replay"))  # a replay world starts again under its id
    await wm.on_geo(tank_geo(12))
    assert "w1" in wm.worlds


async def test_detector_settings_move_to_the_drones_new_id():
    from blade_detector.cluster import Cluster

    c = Cluster("me")
    await c.set("d-old", model="m2", conf=0.4, instance="me")
    await c.move("d-old", "d-new", ("model", "conf"))
    assert c.assign == {"d-new": {"model": "m2", "conf": 0.4}}  # where it runs is not a setting
    await c.set("d-x", model="m3")
    await c.set("d-y", model="m1")
    await c.move("d-x", "d-y", ("model", "conf"))
    assert c.model("d-y") == "m1" and "d-x" not in c.assign  # set for the new id already: kept


async def test_one_world_is_one_recording_with_a_segment_per_connection(tmp_path, ts_bytes):
    from blade_sessions.recorder import Recorder
    from blade_sessions.recording import list_recordings

    rec = Recorder(tmp_path, record_all=True)
    await rec.on_raw(_Msg("raw.d-1", ts_bytes, 100.0, drone="uav1", src="udp:a:1"))
    await rec.on_raw(_Msg("raw.d-2", ts_bytes, 140.0, drone="uav2", src="udp:b:1"))  # joined 40 s later
    await rec.on_raw(_Msg("raw.d-1", ts_bytes, 400.0, drone="uav1", src="udp:a:2"))  # its uplink came back
    assert len(rec.missions) == 1
    (r,) = list_recordings(tmp_path)
    assert r["recording"]  # listed, but not to be replayed yet
    await rec.on_world_info(InfoMsg(wid="w-1", ended=time.time()))  # ingest ended the world
    assert rec.missions == {}
    (r,) = list_recordings(tmp_path)
    assert not r["recording"] and r["mission"] == "m1" and r["map"] == "tiny" and r["wid"] == "w-1"
    by_name = {d["name"]: d for d in r["drones"]}
    assert by_name["uav1"]["start_s"] == 0 and by_name["uav2"]["start_s"] == 40
    assert [x["dir"] for x in by_name["uav1"]["segments"]] == ["uav1/000", "uav1/001"]
    assert [x["start_s"] for x in by_name["uav1"]["segments"]] == [0, 300]
    assert r["duration_s"] == pytest.approx(300, abs=0.01)  # its first chunk to its last


async def test_a_replay_world_ends_only_when_no_push_has_been_open_for_a_while():
    from blade_ingest.worlds import Worlds

    ws = Worlds(alive=lambda key: True)
    ws.join_replay("rw", "rp-1", "m1", "tiny", "uav1")
    now = time.time()
    assert ws.idle(now + 100, 600, {"rw"}, 5) == []  # a push is open (playing or paused)
    assert ws.idle(now + 103, 600, set(), 5) == []  # between two segments of a drone
    assert ws.idle(now + 106, 600, set(), 5) == ["rw"]  # the session stopped


async def test_a_drone_plays_its_segments_one_push_each(tmp_path):
    from blade_sessions.replay import segment_at

    r, (body_a, body_b) = replay_of(
        (track_dir(tmp_path / "a", 5), 0.0), (track_dir(tmp_path / "b", 5), 2.0), speed=10.0
    )
    a, b = r.tracks  # one drone, two segments: 0-0.4 s and 2.0-2.4 s
    a.name = b.name = "uav0"
    r.__post_init__()
    segs = r.drones["uav0"]
    body_a = a.body(r.clock, r._send_truth, segs)
    assert [x async for x in body_a] == [bytes([k]) for k in range(5)]  # played to its end, then its push ends
    assert a.done_at == r.clock.generation and segment_at(segs, 1.0) is b  # the next one, in its own push
    body_b = b.body(r.clock, r._send_truth, segs)
    assert await anext(body_b) == bytes([0])
    r.patch(seek_s=0.1)  # back into the first segment
    with pytest.raises(StopAsyncIteration):
        await anext(body_b)  # its push ends; the first segment's starts again
    assert segment_at(segs, r.clock.position()) is a and segment_at(segs, 3.0) is None


async def test_a_replay_going_back_forgets_what_every_drone_saw(monkeypatch):
    wm, nc = world_service(monkeypatch)
    monkeypatch.setattr(wm, "ended", set())

    def geo(sid, k, media, x):
        pts = [{"tid": 1, "cls": "tank", "grp": "tank", "conf": 0.9, "xyz": [x, 500.0, 5.0], "sigma_m": 1.0}]
        return GeoMsg(
            Envelope(
                sid=sid,
                wid="w1",
                frame=k,
                ts={"capture": time.time(), "media": media},
                data={"pts": pts, "map": "tiny"},
            )
        )

    for k in range(10):  # 40 s into the recording both drones see a tank of their own
        await wm.on_geo(geo("d1", k, 540 + k / 10, 100.0))
        await wm.on_geo(geo("d2", k, 540 + k / 10, 900.0))
    assert len(wm.worlds["w1"].published()) == 2
    await wm.on_geo(geo("d1", 0, 500.0, 100.0))  # a seek back to before d2 joined: only d1 sends
    assert wm.worlds["w1"].published() == [] or all(set(o.seen_by) == {"d1"} for o in wm.worlds["w1"].published())
    assert not [o for o in wm.worlds["w1"].objects.values() if "d2" in o.seen_by]  # nothing d2 saw is left
    forgotten = [x for _, m in nc.sent for x in m["data"].get("forgotten", [])]
    assert len(forgotten) == 2  # both tanks, d2's too
    _, rewind = wm.clocks["w1"].frame("d2", 540.0, time.time())  # d2 joins at 40 s again: not a rewind of its own
    assert not rewind


def test_the_live_missions_list_their_maps_and_drones():
    from blade_ingest.worlds import Worlds

    ws = Worlds(alive=lambda key: True)
    ws.join_live("m1", "altis", "uav1", "udp:a")
    ws.join_live("m1", "stratis", "uav2", "udp:b")
    ws.join_live("m2", "altis", "uav1", "udp:c")
    ws.join_replay("rw", "rp-1", "m1", "altis", "uav1")  # a replay is no live mission
    (m1, m2) = ws.missions()
    assert m1["mission"] == "m1" and sorted(w["map"] for w in m1["worlds"]) == ["altis", "stratis"]
    assert m2["mission"] == "m2" and list(m2["worlds"][0]["drones"].values()) == ["uav1"]


async def test_sessions_health_and_active_recordings_answer():
    from blade_sessions import main as sm

    assert (await sm.health())["ok"]
    assert (await sm.active())["active"] == []
