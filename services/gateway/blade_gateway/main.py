"""gateway: operator sessions, /api/<area>/... proxied to the services (PROXIES), and a WebSocket per session or
mission (/ws?session=<id>, or ?mission=<name>: every live world of that mission, also ones that start later, and every
drone in them): JSON text messages, plus binary frames (b"ZPIF" + uint32 header length + header JSON + JPEG)."""

from __future__ import annotations

import asyncio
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
        wid_list = s.wids
        await websocket.send_text(json.dumps({"type": "session", "data": s.model_dump()}))
    elif mission:
        wid_list = []  # filled below, once worlds.* is subscribed, so no world starting meanwhile is missed
    else:
        await websocket.close(code=4400, reason="give ?session= or ?mission=")
        return

    out: asyncio.Queue = asyncio.Queue(maxsize=256)
    last_preview: dict[str, float] = {}
    nc = state["nc"]
    subs = []

    def put(item: str | bytes) -> None:
        try:
            out.put_nowait(item)
        except asyncio.QueueFull:
            pass  # a slow client loses messages, never stalls the bus

    async def on_msg(msg: Msg) -> None:
        kind = msg.subject.split(".")[0]
        env, blob = decode(msg)
        if kind in ("frames", "detections", "geo") and env.wid not in wid_list:
            return
        if kind == "frames":
            if not env.sid or blob is None:
                return
            t = time.time()
            if t - last_preview.get(env.sid, 0) < 1.0 / PREVIEW_FPS or out.qsize() > 64:
                return
            last_preview[env.sid] = t
            jpeg, w, h = await asyncio.to_thread(_preview, blob, PREVIEW_W)
            tel = env.data.get("tel", {})
            head = json.dumps(
                {
                    "type": "frame",
                    "sid": env.sid,
                    "drone": tel.get("drone"),
                    "frame": env.frame,
                    "w": w,
                    "h": h,
                    "src": tel.get("image"),
                    "ts": env.ts,
                }
            ).encode()
            put(b"ZPIF" + struct.pack(">I", len(head)) + head + jpeg)
            return
        typ = "world." + msg.subject.split(".")[-1] if kind == "world" else kind
        if typ == "detections":
            env.data.pop("tel", None)
        put(
            json.dumps(
                {"type": typ, "sid": env.sid, "wid": env.wid, "frame": env.frame, "ts": env.ts, "data": env.data},
                separators=(",", ":"),
            )
        )

    watched: dict[str, list] = {}  # wid -> its subscriptions

    async def watch(wid: str) -> None:
        """Subscribes to a world's messages and sends its snapshot first."""
        if wid in watched:
            return
        watched[wid] = [
            await nc.subscribe(f"world.{wid}.>", cb=on_msg),
            await nc.subscribe(f"alerts.{wid}", cb=on_msg),
            await nc.subscribe(f"clusters.{wid}", cb=on_msg),
            await nc.subscribe(f"eval.{wid}", cb=on_msg),
        ]
        try:
            r = await state["http"].get(f"{URLS['world']}/worlds/{wid}/snapshot")
            if r.status_code == 200:
                put(json.dumps({"type": "snapshot", "wid": wid, "data": r.json()}))
        except httpx.HTTPError:
            pass

    async def on_world(msg: Msg) -> None:
        """A world started, a drone joined one, or one ended: a new live world of the mission is watched from now
        on, an ended one no more (a session's replay world is kept: it comes back when the session starts again)."""
        env, _ = decode(msg)
        w = env.data
        if w.get("wid") in wid_list:
            put(json.dumps({"type": "world", "wid": w["wid"], "data": w}))
            if w.get("ended") and mission:
                wid_list.remove(w["wid"])
                for sub in watched.pop(w["wid"], []):
                    await sub.unsubscribe()
        elif mission and w.get("kind") == "live" and w.get("mission") == mission and not w.get("ended"):
            wid_list.append(w["wid"])
            put(json.dumps({"type": "world", "wid": w["wid"], "data": w}))
            await watch(w["wid"])

    for subj in ("frames", "detections", "geo"):  # every drone; on_msg keeps the ones in wid_list
        subs.append(await nc.subscribe(f"{subj}.>", cb=on_msg))
    subs.append(await nc.subscribe("worlds.*", cb=on_world))
    if mission:  # the worlds it has now; worlds.* (subscribed above) brings the ones that start from now on
        try:
            r = await state["http"].get(f"{URLS['ingest']}/worlds", params={"mission": mission})
            r.raise_for_status()
            for w in r.json():
                if w["wid"] not in wid_list:
                    wid_list.append(w["wid"])
                    put(json.dumps({"type": "world", "wid": w["wid"], "data": w}))
        except httpx.HTTPError as e:
            log.warning("cannot ask ingest for the worlds of mission %s (%s): only new ones are shown", mission, e)
    for wid in list(wid_list):
        await watch(wid)
    subs.append(await nc.subscribe("diag.>", cb=on_msg))

    async def sender() -> None:
        while True:
            item = await out.get()
            if isinstance(item, bytes):
                await websocket.send_bytes(item)
            else:
                await websocket.send_text(item)

    task = asyncio.create_task(sender())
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
        task.cancel()
        for sub in subs + [x for xs in watched.values() for x in xs]:
            await sub.unsubscribe()


def main() -> None:
    run_app("blade_gateway.main:app", ports.GATEWAY)
