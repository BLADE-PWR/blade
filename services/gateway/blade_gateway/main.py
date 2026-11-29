"""gateway: operator sessions, /api/<area>/... proxied to the services (PROXIES), and a WebSocket per session or
mission (/ws?session=<id>, or ?mission=<name>: every live world of that mission, also ones that start later, and every
drone in them): JSON text messages, plus binary frames (b"ZPIF" + uint32 header length + header JSON + JPEG)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import struct
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from nats.aio.msg import Msg
from PIL import Image
from pydantic import BaseModel

from blade_common import ports
from blade_common.bus import close, connect, decode
from blade_common.contracts import Envelope
from blade_common.service import env_float, env_int, env_str, run_app

from .sessions import Orchestrator, Session, SessionSpec

log = logging.getLogger("gateway")

URLS = {
    "ingest": env_str("INGEST_URL", f"http://127.0.0.1:{ports.INGEST}"),
    "sessions": env_str("SESSIONS_URL", f"http://127.0.0.1:{ports.SESSIONS}"),
    "detector": env_str("DETECTOR_URL", f"http://127.0.0.1:{ports.DETECTOR}"),
    "world": env_str("WORLD_URL", f"http://127.0.0.1:{ports.WORLD}"),
    "terrain": env_str("TERRAIN_URL", f"http://127.0.0.1:{ports.TERRAIN}"),
    "evaluator": env_str("EVALUATOR_URL", f"http://127.0.0.1:{ports.EVALUATOR}"),
    "decision": env_str("DECISION_URL", f"http://127.0.0.1:{ports.DECISION}"),
}
PREVIEW_FPS = env_float("PREVIEW_FPS", 15.0)
PREVIEW_W = env_int("PREVIEW_W", 960)
SESSION_IDLE_S = env_float("SESSION_IDLE_S", 30.0)  # a session nobody watches this long is deleted
PROXIES = {
    "models": ("detector", "/models"),
    "detector": ("detector", "/streams"),
    "routing": ("detector", "/routing"),
    "missions": ("ingest", "/missions"),
    "recordings": ("sessions", "/recordings"),
    "replays": ("sessions", "/replays"),
    "maps": ("terrain", "/maps"),
    "worlds": ("world", "/worlds"),
    "decision": ("decision", "/worlds"),
    "eval": ("evaluator", "/worlds"),
}

orch = Orchestrator(URLS)
state: dict[str, Any] = {}  # "nc": the NATS connection, "http": the client for the services; set at startup


@asynccontextmanager
async def lifespan(app: FastAPI):
    state["nc"] = await connect("gateway")
    orch.nc = state["nc"]
    state["http"] = httpx.AsyncClient(timeout=30)
    reaper = asyncio.create_task(reap())
    yield
    reaper.cancel()
    await state["http"].aclose()
    await close(state["nc"])


async def reap() -> None:
    """Deletes the sessions nobody watches, checking once a second, forever."""
    while True:
        await asyncio.sleep(1.0)
        try:
            await orch.reap(time.time(), SESSION_IDLE_S)
        except Exception:
            log.exception("reap")


app = FastAPI(title="blade gateway", lifespan=lifespan)


@app.get("/health")
async def health():
    return {"ok": True, "nats": bool(state.get("nc") and state["nc"].is_connected), "services": URLS}


@app.post("/sessions")
async def create_session(spec: SessionSpec):
    """Makes a replay session; POST /sessions/{id}/start plays it."""
    return orch.create(spec)


@app.get("/sessions")
async def list_sessions():
    return list(orch.sessions.values())


def _session(sess_id: str) -> Session:
    s = orch.sessions.get(sess_id)
    if s is None:
        raise HTTPException(404, f"no session {sess_id}")
    return s


@app.get("/sessions/{sess_id}")
async def get_session(sess_id: str):
    return _session(sess_id)


@app.post("/sessions/{sess_id}/start")
async def start_session(sess_id: str):
    return await orch.start(_session(sess_id))


@app.post("/sessions/{sess_id}/stop")
async def stop_session(sess_id: str):
    return await orch.stop(_session(sess_id))


@app.delete("/sessions/{sess_id}", status_code=204)
async def delete_session(sess_id: str):
    """Stops the session's replays and forgets it."""
    await orch.delete(_session(sess_id))


class ReplayPatch(BaseModel):
    paused: bool | None = None
    speed: float | None = None
    seek_s: float | None = None
    step: int | None = None
    loop: bool | None = None


@app.patch("/sessions/{sess_id}/replays/{wid}")
async def patch_replay(sess_id: str, wid: str, body: ReplayPatch):
    """Changes the playback of one of the session's replays."""
    s = _session(sess_id)
    if wid not in s.wids:
        raise HTTPException(404, f"no replay into {wid} in session {sess_id}")
    r = await state["http"].patch(f"{URLS['sessions']}/replays/{wid}", json=body.model_dump(exclude_none=True))
    return Response(r.content, r.status_code, media_type="application/json")


@app.get("/detectors")
async def detectors():
    """Returns the live detector replicas and the stream assignments."""
    live, assign = await orch.detectors()
    return {"live": live, "assign": assign}


@app.get("/streams")
async def streams():
    r = await state["http"].get(f"{URLS['ingest']}/streams")
    return Response(r.content, r.status_code, media_type="application/json")


@app.api_route("/api/{area}/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
@app.api_route("/api/{area}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(area: str, request: Request, rest: str = ""):
    """Passes /api/<area>/<rest> on to the service PROXIES names for the area."""
    if area not in PROXIES:
        raise HTTPException(404, f"no API {area}")
    svc, base = PROXIES[area]
    url = f"{URLS[svc]}{base}" + (f"/{rest}" if rest else "")
    headers = {k: v for k, v in request.headers.items() if k.lower() in ("content-type", "accept")}
    try:
        r = await state["http"].request(
            request.method, url, params=request.query_params, content=await request.body(), headers=headers
        )
    except httpx.TimeoutException:
        log.warning("%s is not answering %s %s", svc, request.method, url)
        raise HTTPException(504, f"{svc} is not answering") from None
    except httpx.ConnectError:
        raise HTTPException(502, f"{svc} is not running") from None
    passed = ("content-type", "content-disposition", "x-layer", "x-extent")  # content-disposition: a download's name
    keep = {k: v for k, v in r.headers.items() if k.lower() in passed}
    return Response(r.content, r.status_code, headers=keep)


def _preview(jpeg: bytes, width: int) -> tuple[bytes, int, int]:
    """Returns the frame scaled down to at most `width` pixels wide, as JPEG, with its width and height."""
    im = Image.open(io.BytesIO(jpeg))
    if im.width > width:
        im = im.resize((width, round(im.height * width / im.width)), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=80)
    return buf.getvalue(), im.width, im.height


class Viewer:
    """One WebSocket client: the worlds it watches, their subscriptions, and the messages waiting to be sent."""

    def __init__(self, websocket: WebSocket, wids: list[str], mission: str):
        self.websocket = websocket
        self.wids = wids  # the worlds it watches; for a mission, live worlds join and leave
        self.mission = mission
        self.nc = state["nc"]
        self.out: asyncio.Queue[str | bytes] = asyncio.Queue(maxsize=256)
        self.last_preview: dict[str, float] = {}  # sid -> when its last preview was sent
        self.subs: list = []  # every drone's messages, worlds.*, diag
        self.watched: dict[str, list] = {}  # wid -> its subscriptions

    def put(self, item: str | bytes) -> None:
        """Queues a message for the client; a slow client loses messages, it never stalls the bus."""
        with contextlib.suppress(asyncio.QueueFull):
            self.out.put_nowait(item)

    def put_world(self, w: dict) -> None:
        self.put(json.dumps({"type": "world", "wid": w["wid"], "data": w}))

    async def start(self) -> None:
        """Subscribes to everything the client gets. A mission's current worlds are asked from ingest after worlds.* is
        subscribed, so a world starting meanwhile is not missed."""
        for subj in ("frames", "detections", "geo"):  # every drone; on_msg keeps the ones of its worlds
            self.subs.append(await self.nc.subscribe(f"{subj}.>", cb=self.on_msg))
        self.subs.append(await self.nc.subscribe("worlds.*", cb=self.on_world))
        if self.mission:
            await self.add_mission_worlds()
        for wid in list(self.wids):
            await self.watch(wid)
        self.subs.append(await self.nc.subscribe("diag.>", cb=self.on_msg))

    async def add_mission_worlds(self) -> None:
        """Adds the mission's live worlds, as ingest knows them now."""
        try:
            r = await state["http"].get(f"{URLS['ingest']}/worlds", params={"mission": self.mission})
            r.raise_for_status()
        except httpx.HTTPError as e:
            log.warning("cannot ask ingest for the worlds of mission %s (%s): only new ones are shown", self.mission, e)
            return
        for w in r.json():
            if w["wid"] not in self.wids:
                self.wids.append(w["wid"])
                self.put_world(w)

    async def watch(self, wid: str) -> None:
        """Subscribes to a world's messages and sends its snapshot first."""
        if wid in self.watched:
            return
        self.watched[wid] = [
            await self.nc.subscribe(subj, cb=self.on_msg)
            for subj in (f"world.{wid}.>", f"alerts.{wid}", f"clusters.{wid}", f"eval.{wid}")
        ]
        try:
            r = await state["http"].get(f"{URLS['world']}/worlds/{wid}/snapshot")
            if r.status_code == 200:
                self.put(json.dumps({"type": "snapshot", "wid": wid, "data": r.json()}))
        except httpx.HTTPError:
            pass

    async def unwatch(self, wid: str) -> None:
        self.wids.remove(wid)
        for sub in self.watched.pop(wid, []):
            await sub.unsubscribe()

    async def on_world(self, msg: Msg) -> None:
        """A world started, a drone joined one, or one ended: a new live world of the mission is watched from now on,
        an ended one no more (a session's replay world is kept: it comes back when the session starts again)."""
        env, _ = decode(msg)
        w = env.data
        if w.get("wid") in self.wids:
            self.put_world(w)
            if w.get("ended") and self.mission:
                await self.unwatch(w["wid"])
        elif self.mission and w.get("kind") == "live" and w.get("mission") == self.mission and not w.get("ended"):
            self.wids.append(w["wid"])
            self.put_world(w)
            await self.watch(w["wid"])

    async def on_msg(self, msg: Msg) -> None:
        """Passes a bus message on: a frame as a preview, anything else as JSON."""
        kind = msg.subject.split(".")[0]
        env, blob = decode(msg)
        if kind in ("frames", "detections", "geo") and env.wid not in self.wids:
            return
        if kind == "frames":
            if env.sid and blob is not None:
                await self.put_preview(env, blob)
            return
        typ = "world." + msg.subject.split(".")[-1] if kind == "world" else kind
        if typ == "detections":
            env.data.pop("tel", None)  # the client has it from the frame
        message = {"type": typ, "sid": env.sid, "wid": env.wid, "frame": env.frame, "ts": env.ts, "data": env.data}
        self.put(json.dumps(message, separators=(",", ":")))

    async def put_preview(self, env: Envelope, jpeg: bytes) -> None:
        """Queues a scaled-down frame, at most PREVIEW_FPS per drone, and none while the client is behind."""
        assert env.sid
        t = time.time()
        if t - self.last_preview.get(env.sid, 0) < 1.0 / PREVIEW_FPS or self.out.qsize() > 64:
            return
        self.last_preview[env.sid] = t
        small, w, h = await asyncio.to_thread(_preview, jpeg, PREVIEW_W)
        tel = env.data.get("tel", {})
        head = {"type": "frame", "sid": env.sid, "drone": tel.get("drone"), "frame": env.frame, "w": w, "h": h}
        head_bytes = json.dumps({**head, "src": tel.get("image"), "ts": env.ts}).encode()
        self.put(b"ZPIF" + struct.pack(">I", len(head_bytes)) + head_bytes + small)

    async def send_forever(self) -> None:
        while True:
            item = await self.out.get()
            if isinstance(item, bytes):
                await self.websocket.send_bytes(item)
            else:
                await self.websocket.send_text(item)

    async def close(self) -> None:
        for sub in self.subs + [x for xs in self.watched.values() for x in xs]:
            await sub.unsubscribe()


@app.websocket("/ws")
async def ws(websocket: WebSocket, session: str | None = None, mission: str = ""):
    """Streams a session's or a live mission's worlds to one client until it leaves: every message of their worlds
    and drones, and frame previews at PREVIEW_FPS."""
    await websocket.accept()
    if session:
        s = orch.sessions.get(session)
        if s is None:
            await websocket.close(code=4404, reason=f"no session {session}")
            return
        await websocket.send_text(json.dumps({"type": "session", "data": s.model_dump()}))
        viewer = Viewer(websocket, s.wids, "")
    elif mission:
        viewer = Viewer(websocket, [], mission)
    else:
        await websocket.close(code=4400, reason="give ?session= or ?mission=")
        return

    await viewer.start()
    sending = asyncio.create_task(viewer.send_forever())
    if session:
        orch.viewers[session] += 1
    try:
        while True:  # only to notice the client leaving
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        if session in orch.sessions:  # no viewers left: paused, and orch.reap deletes it after SESSION_IDLE_S
            await orch.unwatched(orch.sessions[session])
        sending.cancel()
        await viewer.close()


def main() -> None:
    run_app("blade_gateway.main:app", ports.GATEWAY)
