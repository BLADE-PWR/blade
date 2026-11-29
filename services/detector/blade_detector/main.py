"""detector: frames.<sid> -> detections.<sid>. ONNX Runtime YOLO, one BoT-SORT per stream.
One slot per stream (newest frame wins); waiting frames of several streams form one batch.
MODEL=oracle uses sim truth instead (oracle.py). MODEL=auto (the default) picks the model per frame from the scale
of the scene (routing.py); a stream gets empty detections (model "none") while no model covers it."""

from __future__ import annotations

import asyncio
import io
import logging
import shutil
import time
import zipfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

import cv2
import numpy as np
from fastapi import FastAPI, HTTPException, UploadFile
from nats.aio.client import Client as NATS
from nats.aio.msg import Msg
from pydantic import BaseModel, Field

from blade_common import ports
from blade_common.bus import close, connect, decode, forward, now, publish
from blade_common.contracts import DetectionsData, Envelope
from blade_common.service import Diag, env_float, env_int, env_str, run_app
from blade_common.util import extract_folder, find_in_zip

from .cluster import HEARTBEAT_S, Cluster
from .ground import auto_imgsz, too_big
from .oracle import Oracle
from .package import ModelPackage, detect_batch, find_packages
from .routing import Entry, Router, Routing, describe, scale_range
from .tracking import StreamTracker

log = logging.getLogger("detector")

MODELS_DIR = Path(env_str("MODELS_DIR", "models"))
DEFAULT_MODEL = env_str("MODEL", "auto")
# the models auto mode chooses from until the operator sets them
AUTO_MODELS = [m for m in env_str("AUTO_MODELS", "arma_detector_v2_auto@2").split(",") if m]
MAX_BATCH = env_int("MAX_BATCH", 8)
SUBJECTS = env_str("STREAMS", "frames.>")
MAX_FPS = env_float("MAX_FPS", 0.0)  # live streams: at most this many frames/s per stream (0 = all)
SCAN_S = 5.0  # how often a replica looks in MODELS_DIR for packages another replica received by POST /models
ORACLE_IDS = ("oracle", Oracle.id)
AUTO = "auto"
NO_MODEL = "none"  # what an auto stream runs while no model covers its scale


def default_routing() -> Routing:
    """Returns the routing auto mode uses until the operator sets one: AUTO_MODELS with their model.yaml ranges."""
    return Routing(models=[Entry(model=m) for m in AUTO_MODELS])


@dataclass
class Frame:
    sid: str
    env: Envelope
    jpeg: bytes
    t_in: float


class Detector:
    nc: NATS  # set at startup

    def __init__(self):
        self.packages: dict[str, ModelPackage] = {}
        self.tried: set[Path] = set()  # package folders of MODELS_DIR already loaded (or found bad)
        self.trackers: dict[tuple[str, str], StreamTracker] = {}
        self.top_tid: dict[str, int] = {}  # sid -> highest track id sent, where its next tracker continues
        self.slots: dict[str, Frame] = {}  # sid -> its newest frame not yet run
        self.ready = asyncio.Event()
        self.oracle = Oracle()
        self.diag = Diag("detector")
        self.cluster = Cluster()
        self.router = Router()
        self.last_frame: dict[str, float] = {}  # sid -> when its last frame arrived
        self.accepted: dict[str, float] = {}  # sid -> when the last live frame was taken

    def model_for(self, sid: str) -> str:
        """Returns the model set for stream sid: a package id, the oracle's or "auto"."""
        mid = self.cluster.model(sid) or DEFAULT_MODEL
        return Oracle.id if mid in ORACLE_IDS else mid  # one id for the oracle, the one /models lists

    def routing(self) -> Routing:
        """Returns the auto routing in force."""
        return self.cluster.routing or default_routing()

    def routing_view(self, routing: Routing | None = None) -> dict:
        """Returns the routing as GET /routing shows it, and whether it was set in the UI rather than AUTO_MODELS."""
        return describe(routing or self.routing(), self.packages) | {"custom": self.cluster.routing is not None}

    def auto_state(self, sid: str) -> dict | None:
        """Returns what auto runs for a stream ({active, px}). Only the replica that runs the stream routes it; the
        others read it from that replica's heartbeat, so any replica answers for any stream."""
        if not self.cluster.mine(sid):
            return self.cluster.peers.get(self.cluster.owner(sid) or "", {}).get("auto", {}).get(sid)
        c = self.router.current(sid)
        return None if c is None else {"active": c.model, "px": None if c.px is None else round(c.px, 1)}

    def resolve(self, sid: str, env: Envelope, t: float) -> str:
        """Returns the model that runs this frame: the stream's own, or for auto the one routing picks ("none" when
        no model covers the scene)."""
        mid = self.model_for(sid)
        if mid != AUTO:
            return mid
        tel = env.data["tel"]
        size = env.data.get("jpeg") or tel["image"]
        before = self.router.current(sid)
        pick = self.router.choose(self.routing(), self.packages, sid, tel, size["w"], size["h"], t)
        if before is not None and before.model != pick.model:
            log.info("%s: auto model %s -> %s", sid, before.model, pick.model)
            for key in [k for k in self.trackers if k[0] == sid]:
                del self.trackers[key]  # its ids go on from top_tid; stale tracks must not match new objects
        return pick.model or NO_MODEL

    def load_new_packages(self) -> list[str]:
        """Loads the packages that appeared in MODELS_DIR since the last look. Returns their ids. POST /models
        unpacks a zip on the one replica the gateway reaches; the folder is shared, so the others load it here."""
        new = [p for p in find_packages(MODELS_DIR, self.tried).values() if p.id not in self.packages]
        for p in new:
            self.packages[p.id] = p
            log.info("new model package %s", p.id)
        return [p.id for p in new]

    async def watch_models(self) -> None:
        """Looks for new packages every SCAN_S, forever."""
        while True:
            await asyncio.sleep(SCAN_S)
            try:
                await asyncio.to_thread(self.load_new_packages)
            except Exception:
                log.exception("model scan")

    def use_loaded_for_auto(self) -> None:
        """Makes auto run the first model there is when none of AUTO_MODELS is loaded: better than empty frames."""
        if self.packages and not any(m in self.packages for m in AUTO_MODELS):
            AUTO_MODELS[:] = list(self.packages)[:1]
            log.error("no AUTO_MODELS package found in %s: auto uses %s", MODELS_DIR, AUTO_MODELS[0])

    def first_model(self) -> str:
        """Returns the first loaded model of the routing, or "none"."""
        return next((e.model for e in self.routing().models if e.model in self.packages), NO_MODEL)

    def active_model(self, sid: str) -> str:
        """Returns the model stream sid runs now."""
        mid = self.model_for(sid)
        if mid != AUTO:
            return mid
        c = self.router.current(sid)
        return (c.model or NO_MODEL) if c else self.first_model()

    def conf_for(self, sid: str) -> float:
        """Returns the box threshold of stream sid: the one set for it, else its model's."""
        conf, pkg = self.cluster.conf(sid), self.packages.get(self.active_model(sid))
        return conf if conf is not None else pkg.conf_track if pkg else 0.0

    def status(self) -> dict:
        """Returns this replica's heartbeat: its models, the streams it runs and what auto picked for them."""
        t = now()
        streams = sorted(s for s, ts in self.last_frame.items() if t - ts < 5)
        auto = {sid: s for sid in streams if self.cluster.mine(sid) and (s := self.auto_state(sid))}
        return {"models": list(self.packages) + [Oracle.id], "streams": streams, "auto": auto}

    def tracker(self, sid: str, pkg: ModelPackage) -> StreamTracker:
        """Returns the tracker of stream sid for this model, a new one (going on from top_tid) when it has none."""
        key = (sid, pkg.id)
        if key not in self.trackers:
            self.trackers[key] = StreamTracker(pkg.tracker_args, self.top_tid.get(sid, 0))
        return self.trackers[key]

    async def on_frame(self, msg: Msg) -> None:
        """Puts a frame in its stream's slot, replacing one still waiting there."""
        env, jpeg = decode(msg)
        sid = env.sid
        if not sid or jpeg is None or not self.cluster.mine(sid):
            return
        t = now()
        self.diag.got(sid)
        self.last_frame[sid] = t
        if MAX_FPS > 0 and t - self.accepted.get(sid, 0.0) < 1.0 / MAX_FPS:
            self.diag.drop(sid)
            return
        self.accepted[sid] = t
        if sid in self.slots:
            self.diag.drop(sid)
        self.slots[sid] = Frame(sid, env, jpeg, t)
        self.ready.set()

    async def on_world_info(self, msg: Msg) -> None:
        """Moves a drone's model and threshold to its new stream id (it reconnected after its world ended, or changed
        maps), and forgets the streams of an ended world."""
        env, _ = decode(msg)
        w = env.data
        for sid, old in (w.get("previous") or {}).items():
            await self.cluster.move(old, sid, ("model", "conf"))
        if w.get("ended"):
            for sid in w.get("drones") or {}:
                for key in [k for k in self.trackers if k[0] == sid]:
                    del self.trackers[key]
                for d in (self.top_tid, self.slots, self.last_frame, self.accepted):
                    d.pop(sid, None)
                self.router.forget(sid)

    async def on_truth(self, msg: Msg) -> None:
        """Hands sim truth to the oracle."""
        env, _ = decode(msg)
        if not env.sid:
            return
        if msg.subject.startswith("registry."):
            self.oracle.on_spawn(env.sid, env.data)
        else:
            self.oracle.on_truth(env.sid, env.data)

    async def run(self) -> None:
        """Runs the waiting frames, batched per model, and publishes their detections, forever."""
        while True:
            await self.ready.wait()
            self.ready.clear()
            work, self.slots = self.slots, {}
            by_model: dict[str, list[Frame]] = {}
            for sid, f in work.items():
                by_model.setdefault(self.resolve(sid, f.env, f.t_in), []).append(f)
            for model_id, frames in by_model.items():
                for k in range(0, len(frames), MAX_BATCH):
                    try:
                        results = await asyncio.to_thread(self.process, model_id, frames[k : k + MAX_BATCH])
                    except Exception:
                        log.exception("%s: batch failed", model_id)
                        continue
                    for env in results:
                        await publish(self.nc, f"detections.{env.sid}", env)
                        self.diag.sent(env.sid or "", latency_s=now() - (env.stamp_s("capture") or now()))
            for sid in work:
                self.diag.queue(sid, int(sid in self.slots))

    @staticmethod
    def detections(env: Envelope, model: str, dets: list, t_in: float) -> Envelope:
        """Returns the detections.<sid> envelope of a frame."""
        tel = env.data["tel"]
        data = DetectionsData(model=model, img=(tel["image"]["w"], tel["image"]["h"]), dets=dets, tel=tel)
        return forward(env, data.model_dump(exclude_none=True), "detector", t_in)

    def process(self, model_id: str, frames: list[Frame]) -> list[Envelope]:
        """Runs one model on frames (several streams). Returns their detections.<sid> envelopes; a frame whose JPEG
        does not decode is left out."""
        if model_id == NO_MODEL:  # no model covers the scale: say so with a frame that has no boxes
            for f in frames:
                self.diag.skip(f.sid)
            return [self.detections(f.env, NO_MODEL, [], f.t_in) for f in frames]
        if model_id in ORACLE_IDS:
            return [
                self.detections(f.env, Oracle.id, self.oracle.detect(f.sid, f.env.data["tel"]), f.t_in) for f in frames
            ]
        pkg = self.packages.get(model_id)
        if pkg is None:
            raise RuntimeError(f"no model package {model_id} in {MODELS_DIR}")
        decoded = [(f, cv2.imdecode(np.frombuffer(f.jpeg, np.uint8), cv2.IMREAD_COLOR)) for f in frames]
        ok: list[tuple[Frame, np.ndarray]] = [(f, img) for f, img in decoded if img is not None]
        groups: dict[tuple, list[int]] = {}  # (image shape, input size) -> indices into ok: one batch each
        for i, (f, img) in enumerate(ok):
            size = auto_imgsz(pkg.imgsz, pkg.auto_imgsz, f.env.data["tel"], img.shape[1], img.shape[0])
            groups.setdefault((img.shape, size), []).append(i)
        results: list = [None] * len(ok)
        for (_, size), idx in groups.items():
            for i, r in zip(idx, detect_batch(pkg, [ok[i][1] for i in idx], pkg.conf_track, imgsz=size)):
                results[i] = r
        out = []
        for (f, img), (xyxy, conf, cls) in zip(ok, results):
            sid, env, t_in = f.sid, f.env, f.t_in
            tel = env.data["tel"]
            w, h = tel["image"]["w"], tel["image"]["h"]
            sx, sy = w / img.shape[1], h / img.shape[0]
            keep = ~too_big(pkg.max_m, tel, xyxy, conf, cls, sx, sy)
            xyxy, conf, cls = xyxy[keep], conf[keep], cls[keep]
            rows = self.tracker(sid, pkg).update(xyxy, conf, cls, img)
            if len(rows):
                self.top_tid[sid] = max(self.top_tid.get(sid, 0), int(rows[:, 4].max()))
            dets, used, floor = [], set(), self.conf_for(sid)
            for x1, y1, x2, y2, tid, cf, c, di in rows:
                used.add(int(di))
                if cf >= floor:  # weaker tracked boxes still keep the track alive inside the tracker
                    dets.append(_det(pkg, int(c), float(cf), (x1, y1, x2, y2), sx, sy, int(tid)))
            for i in range(len(conf)):
                if i not in used and conf[i] >= max(floor, pkg.conf_detect):
                    dets.append(_det(pkg, int(cls[i]), float(conf[i]), xyxy[i], sx, sy, None))
            data = DetectionsData(model=pkg.id, img=(w, h), dets=dets, tel=tel)
            out.append(forward(env, data.model_dump(exclude_none=True), "detector", t_in))
        return out


def _det(
    pkg: ModelPackage, c: int, conf: float, box: np.ndarray | tuple, sx: float, sy: float, tid: int | None
) -> dict:
    """Returns one detection, its box scaled by (sx, sy) into tel pixels."""
    x1, y1, x2, y2 = box
    return {
        "tid": tid,
        "cls": pkg.classes[c],
        "grp": pkg.group_of[c],
        "conf": round(conf, 3),
        "box": [round(float(x1) * sx, 1), round(float(y1) * sy, 1), round(float(x2) * sx, 1), round(float(y2) * sy, 1)],
    }


svc = Detector()


@asynccontextmanager
async def lifespan(app: FastAPI):
    svc.packages = find_packages(MODELS_DIR, svc.tried)
    log.info("model packages: %s; default %s", list(svc.packages) or "none", DEFAULT_MODEL)
    if DEFAULT_MODEL == AUTO:
        svc.use_loaded_for_auto()
    for m in AUTO_MODELS if DEFAULT_MODEL == AUTO else [DEFAULT_MODEL]:
        if m in svc.packages:
            await asyncio.to_thread(svc.packages[m].session)
        elif m not in ORACLE_IDS:
            log.warning("model %s not found in %s", m, MODELS_DIR)
    svc.nc = await connect("detector")
    await svc.cluster.connect(svc.nc)
    await svc.nc.subscribe(SUBJECTS, cb=svc.on_frame)
    await svc.nc.subscribe("truth.>", cb=svc.on_truth)
    await svc.nc.subscribe("registry.>", cb=svc.on_truth)
    await svc.nc.subscribe("worlds.*", cb=svc.on_world_info)
    tasks = [
        asyncio.create_task(svc.run()),
        asyncio.create_task(svc.diag.run(svc.nc)),
        asyncio.create_task(svc.cluster.run(svc.status)),
        asyncio.create_task(svc.watch_models()),
    ]
    yield
    for t in tasks:
        t.cancel()
    await close(svc.nc)


app = FastAPI(title="blade detector", lifespan=lifespan)


@app.get("/health")
async def health():
    return {
        "ok": True,
        "default_model": DEFAULT_MODEL,
        "models": list(svc.packages),
        "streams": {sid: svc.active_model(sid) for sid in {k[0] for k in svc.trackers}},
    }


@app.get("/models")
async def models():
    return [p.info() for p in svc.packages.values()] + [{"id": Oracle.id, "name": "oracle", "classes": []}]


@app.get("/models/{mid}")
async def model(mid: str):
    p = svc.packages.get(mid) or _404(mid)
    return p.info()


@app.post("/models")
async def upload_model(file: UploadFile):
    """Adds a model package from a zip (model.yaml, model.onnx, tracker.yaml, in any folder of it)."""
    z = zipfile.ZipFile(io.BytesIO(await file.read()))
    prefix = find_in_zip(z, "model.yaml")
    if prefix is None:
        raise HTTPException(400, "zip has no model.yaml")
    tmp = MODELS_DIR / f".upload-{time.time_ns()}"
    extract_folder(z, prefix, tmp)
    try:
        pkg = ModelPackage.load(tmp)
    except Exception as e:
        shutil.rmtree(tmp)
        raise HTTPException(400, f"bad package: {e}") from e
    dest = MODELS_DIR / f"{pkg.name}_v{pkg.version}"
    if dest.exists() or pkg.id in svc.packages:
        shutil.rmtree(tmp)
        raise HTTPException(409, f"{pkg.id} exists")
    tmp.rename(dest)
    svc.packages[pkg.id] = ModelPackage.load(dest)
    return svc.packages[pkg.id].info()


class StreamModel(BaseModel):
    model: str


@app.get("/streams/{sid}/model")
async def get_model(sid: str):
    out = {"sid": sid, "model": svc.model_for(sid)}
    if out["model"] == AUTO and (state := svc.auto_state(sid)):
        out |= state
    return out


@app.put("/streams/{sid}/model")
async def set_model(sid: str, body: StreamModel):
    mid = Oracle.id if body.model in ORACLE_IDS else body.model
    if mid not in svc.packages and mid not in (Oracle.id, AUTO):
        _404(mid)
    await svc.cluster.set(sid, model=mid, conf=None)  # a threshold belongs to its model
    svc.router.forget(sid)
    for key in [k for k in svc.trackers if k[0] == sid]:
        del svc.trackers[key]
    return {"sid": sid, "model": mid}


@app.get("/routing")
async def get_routing():
    return svc.routing_view()


@app.put("/routing")
async def set_routing(routing: Routing):
    """Sets the models the auto mode chooses from, in priority order, with the ranges (min_px, max_px) it uses.
    Each model must be loaded on every live replica, or the streams of the others would skip it."""
    for e in routing.models:
        if e.model not in svc.packages:
            _404(e.model)
        if lacking := svc.cluster.lacking(e.model):
            raise HTTPException(
                409,
                f"{e.model} is not loaded on {', '.join(lacking)} yet: a new package reaches "
                f"every replica within {SCAN_S + HEARTBEAT_S:g} s, try again then",
            )
        _, lo, hi = scale_range(svc.packages[e.model], e)  # one limit alone can cross the other from model.yaml
        if lo >= hi:
            raise HTTPException(400, f"{e.model}: min_px {lo:g} must be below max_px {hi:g} (empty = model.yaml)")
    await svc.cluster.set_routing(routing)
    return svc.routing_view(routing)


@app.delete("/routing")
async def reset_routing():
    await svc.cluster.set_routing(None)
    return svc.routing_view()


class StreamConf(BaseModel):
    conf: float = Field(ge=0.0, le=1.0)


@app.get("/streams/{sid}/conf")
async def get_conf(sid: str):
    return {"sid": sid, "conf": svc.conf_for(sid)}


@app.put("/streams/{sid}/conf")
async def set_conf(sid: str, body: StreamConf):
    await svc.cluster.set(sid, conf=body.conf)
    return {"sid": sid, "conf": body.conf}


@app.get("/cluster")
async def cluster():
    c = svc.cluster
    return {
        "me": c.me,
        "live": c.live,
        "assign": c.assign,
        "owners": {sid: c.owner(sid) for sid in set(c.assign) | set(svc.last_frame)},
    }


@app.post("/detect")
async def detect_one(file: UploadFile, model: str | None = None, conf: float | None = None):
    """Runs a model on one uploaded image, without tracking."""
    mid = model or (svc.first_model() if DEFAULT_MODEL == AUTO else DEFAULT_MODEL)
    pkg = svc.packages.get(mid) or _404(mid)
    img = cv2.imdecode(np.frombuffer(await file.read(), np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise HTTPException(400, "not an image")
    ((xyxy, cf, cl),) = await asyncio.to_thread(detect_batch, pkg, [img], conf or pkg.conf_detect)
    return {
        "model": pkg.id,
        "img": [img.shape[1], img.shape[0]],
        "dets": [_det(pkg, int(c), float(s), b, 1.0, 1.0, None) for b, s, c in zip(xyxy, cf, cl)],
    }


def _404(what: str) -> NoReturn:
    raise HTTPException(404, f"not found: {what}")


def main() -> None:
    run_app("blade_detector.main:app", ports.DETECTOR)
