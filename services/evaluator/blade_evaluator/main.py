"""evaluator: truth + geo.<sid> + world.<wid>.objects -> eval.<wid> (2/s): CEP per group, detection counts,
30 s prediction error, hidden badge counts, false objects. Matched samples also go to EVAL_DIR/*.csv
(tools/eval_report.py). Times are the world clock (from world.<wid>.objects): nothing is scored while a replay is
paused."""

from __future__ import annotations

import asyncio
import csv
import logging
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import IO

from fastapi import FastAPI, HTTPException
from nats.aio.client import Client as NATS
from nats.aio.msg import Msg

from blade_common import ports
from blade_common.bus import close, connect, decode, publish
from blade_common.contracts import Envelope, EvalData, Vec2
from blade_common.service import env_float, env_str, run_app
from blade_common.util import inside

from .evaluate import TRUTH_GROUP, Placed, StreamTruth, WorldEval, count_stats, hidden_badges, match

log = logging.getLogger("evaluator")
EVAL_DIR = Path(env_str("EVAL_DIR", "state/eval"))
WINDOW_S = env_float("WINDOW_S", 30.0)
COLUMNS = ["t", "level", "wid", "sid", "frame", "grp", "truth_id", "est", "err_m", "tx", "ty", "ex", "ey"]


class Evaluator:
    nc: NATS  # set at startup

    def __init__(self):
        self.truth: dict[str, StreamTruth] = defaultdict(StreamTruth)  # sid -> its game's truth
        self.sid_wid: dict[str, str] = {}
        self.objects: dict[str, dict[str, dict]] = defaultdict(dict)  # wid -> oid -> world object
        self.evals: dict[str, WorldEval] = {}
        self.writers: dict[str, tuple[IO, csv.DictWriter]] = {}  # wid -> its CSV file
        self.ended: set[str] = set()  # worlds ingest ended: messages still on their way for them are dropped
        self.clock: dict[str, float] = {}  # wid -> world clock, s
        self.scored: dict[str, float] = {}  # wid -> world clock of its last evaluation

    def ev(self, wid: str) -> WorldEval:
        """Returns the samples of world wid, starting them when it is new."""
        if wid not in self.evals:
            self.evals[wid] = WorldEval(wid, WINDOW_S)
        return self.evals[wid]

    def write(self, wid: str, **row: object) -> None:
        """Writes one sample to world wid's CSV (a new file, EVAL_DIR/eval_<wid>_<time>.csv, for its first one)."""
        if wid not in self.writers:
            EVAL_DIR.mkdir(parents=True, exist_ok=True)
            f = open(EVAL_DIR / f"eval_{wid}_{time.strftime('%Y%m%d_%H%M%S')}.csv", "w", newline="")
            w = csv.DictWriter(f, COLUMNS)
            w.writeheader()
            self.writers[wid] = (f, w)
        self.writers[wid][1].writerow({"wid": wid, **row})

    async def on_world_info(self, msg: Msg) -> None:
        """Drops a world once ingest has ended it, closing its CSV."""
        env, _ = decode(msg)
        wid = env.data["wid"]
        if not env.data.get("ended"):
            self.ended.discard(wid)  # a replay world comes back under its id when its session starts again
            return
        self.ended.add(wid)
        self.evals.pop(wid, None)
        self.objects.pop(wid, None)
        self.clock.pop(wid, None)
        self.scored.pop(wid, None)
        if wid in self.writers:
            self.writers.pop(wid)[0].close()
        for sid in [s for s, w in self.sid_wid.items() if w == wid]:
            del self.sid_wid[sid]
            self.truth.pop(sid, None)

    async def on_truth(self, msg: Msg) -> None:
        """Keeps a frame's true positions."""
        env, _ = decode(msg)
        if not env.sid or not env.wid or env.wid in self.ended:
            return
        self.sid_wid[env.sid] = env.wid
        self.truth[env.sid].add_truth(env.data)

    async def on_geo(self, msg: Msg) -> None:
        """Scores one frame's georef points against the truth in the camera's view (level `geo`)."""
        env, _ = decode(msg)
        sid, wid = env.sid, env.wid
        if not sid or not wid or wid in self.ended:
            return
        self.sid_wid[sid] = wid
        st = self.truth[sid]
        fp = [p for p in env.data.get("footprint", []) if p]
        st.footprint = fp if len(fp) >= 3 else None
        truth = st.in_view(env.frame)
        t = self.clock.get(wid)
        if not truth or t is None:
            return
        est = [
            Placed(k, p["grp"], (p["xyz"][0], p["xyz"][1]))
            for k, p in enumerate(env.data.get("pts", []))
            if p.get("xyz") and p["grp"] in TRUTH_GROUP.values()
        ]
        pairs, _, _ = match(truth, est)
        true_xy = {u.key: u.xy for u in truth}
        ev = self.ev(wid)
        for p in pairs:
            e = est[p.est_key]  # geo points are keyed by their index
            ev.add("geo", e.grp, p.err, t)
            tx, ty = true_xy[p.truth_key]
            self.write(
                wid,
                t=round(t, 3),
                level="geo",
                sid=sid,
                frame=env.frame,
                grp=e.grp,
                truth_id=p.truth_key,
                est=e.key,
                err_m=round(p.err, 3),
                tx=tx,
                ty=ty,
                ex=e.xy[0],
                ey=e.xy[1],
            )

    async def on_world(self, msg: Msg) -> None:
        """Keeps the world's objects and its clock up to date."""
        env, _ = decode(msg)
        wid = msg.subject.split(".")[1]
        if wid in self.ended:
            return
        objs = self.objects[wid]
        if env.data.get("t"):
            self.clock[wid] = env.data["t"]
        for o in env.data.get("objects", []):
            objs[o["oid"]] = o
        for oid in env.data.get("expired", []) + env.data.get("forgotten", []):
            objs.pop(oid, None)

    async def tick(self) -> None:
        """Evaluates every world whose clock moved, twice a second, forever."""
        while True:
            await asyncio.sleep(0.5)
            for wid in sorted(set(self.sid_wid.values())):
                t = self.clock.get(wid)
                if t is None or t == self.scored.get(wid):
                    continue  # no world clock yet, or a paused replay: nothing new to score
                self.scored[wid] = t
                try:
                    await self.evaluate(wid, t)
                except Exception:
                    log.exception("eval %s", wid)
            for f, _ in self.writers.values():
                f.flush()

    async def evaluate(self, wid: str, t: float) -> None:
        """Scores world wid's objects at world time t against the truth and publishes eval.<wid>."""
        sids = [s for s, w in self.sid_wid.items() if w == wid]
        # streams of one world film one game: an object in view of two drones counts once
        seen: dict[int, Placed] = {}  # truth id -> the unit, keyed (sid, id)
        everywhere: dict[int, Placed] = {}  # also out of view: drawn on the map, not scored
        footprints = []
        for sid in sids:
            st = self.truth[sid]
            for u in st.known():
                everywhere[u.key] = u
            for u in st.in_view():
                seen[u.key] = Placed((sid, u.key), u.grp, u.xy)
            if st.footprint:
                footprints.append(st.footprint)
        truth = list(seen.values())
        objs = self.objects[wid]
        est = [Placed(o["oid"], o["grp"], tuple(o["xy"])) for o in objs.values() if o.get("state") == "active"]
        pairs, _, unmatched_e = match(truth, est)
        ev = self.ev(wid)
        by_truth = {p.truth_key: p for p in pairs}
        est_xy = {e.key: e.xy for e in est}
        out = []
        for u in truth:
            sid, tid = u.key
            p = by_truth.get(u.key)
            out.append(
                {
                    "truth_id": tid,
                    "grp": u.grp,
                    "xy": u.xy,
                    "oid": None if p is None else p.est_key,
                    "err_m": None if p is None else round(p.err, 2),
                }
            )
            ev.detect[u.grp][1] += 1
            if p is None:
                continue
            ev.detect[u.grp][0] += 1
            ev.add("world", u.grp, p.err, t)
            ev.forecast(objs[p.est_key], tid)
            ex, ey = est_xy[p.est_key]
            self.write(
                wid,
                t=round(t, 3),
                level="world",
                sid=sid,
                grp=u.grp,
                truth_id=tid,
                est=p.est_key,
                err_m=round(p.err, 3),
                tx=u.xy[0],
                ty=u.xy[1],
                ex=ex,
                ey=ey,
            )
        for c in ev.check(t, {tid: u.xy for tid, u in everywhere.items()}):
            tx, ty = c.true_xy
            row = {"t": round(t, 3), "grp": c.grp, "truth_id": c.tid, "est": c.oid, "tx": tx, "ty": ty}
            self.write(wid, **row, level="pred", err_m=round(c.pred_err, 3), ex=c.predicted[0], ey=c.predicted[1])
            self.write(wid, **row, level="still", err_m=round(c.still_err, 3))
        # units seen now are not in a badge: a squad half outside a building has only the rest hidden
        matched = {tid for _, tid in by_truth}
        unseen: list[Vec2] = [u.xy for tid, u in everywhere.items() if tid not in matched]
        for g, n in hidden_badges(list(objs.values()), unseen):
            ev.add("hidden", "all", len(g) - n, t)
            cx, cy = (sum(o["xy"][i] for o in g) / len(g) for i in (0, 1))
            self.write(
                wid,
                t=round(t, 3),
                level="hidden",
                grp="all",
                truth_id=n,
                est=len(g),
                err_m=len(g) - n,
                ex=round(cx, 2),
                ey=round(cy, 2),
            )
        false = [est[i].key for i in unmatched_e if any(inside(fp, *est[i].xy) for fp in footprints)]
        ev.trim(t)
        summ = ev.summary("world")
        still = ev.summary("still")
        prediction = {
            grp: {**s, "still_cep50_m": still[grp]["cep50_m"], "still_cep90_m": still[grp]["cep90_m"]}
            for grp, s in ev.summary("pred").items()
            if s["n"]
        }
        groups = {}
        for grp in {x["grp"] for x in out} | set(summ):
            mine = [x for x in out if x["grp"] == grp]
            groups[grp] = {
                **summ.get(grp, {"n": 0}),
                "detected": sum(x["oid"] is not None for x in mine),
                "in_view": len(mine),
            }
        out += [
            {"truth_id": tid, "grp": u.grp, "xy": u.xy, "in_view": False}
            for tid, u in everywhere.items()
            if tid not in seen
        ]
        hidden = count_stats([d for _, d in ev.samples["hidden"]["all"]])
        data = EvalData.model_validate(
            {
                "window_s": WINDOW_S,
                "groups": groups,
                "prediction": prediction,
                "hidden_count": hidden,
                "truth": out,
                "false_objects": false,
            }
        )
        env = Envelope(wid=wid, ts={"evaluator": [time.time()] * 2}, data=data.model_dump(exclude_none=True))
        await publish(self.nc, f"eval.{wid}", env)


svc = Evaluator()


@asynccontextmanager
async def lifespan(app: FastAPI):
    svc.nc = await connect("evaluator")
    await svc.nc.subscribe("truth.>", cb=svc.on_truth)
    await svc.nc.subscribe("geo.>", cb=svc.on_geo)
    await svc.nc.subscribe("world.*.objects", cb=svc.on_world)
    await svc.nc.subscribe("worlds.*", cb=svc.on_world_info)
    task = asyncio.create_task(svc.tick())
    yield
    task.cancel()
    for f, _ in svc.writers.values():
        f.close()
    await close(svc.nc)


app = FastAPI(title="blade evaluator", lifespan=lifespan)


@app.get("/health")
async def health():
    return {"ok": True, "worlds": sorted(svc.evals), "csv": str(EVAL_DIR)}


def _ev(wid: str) -> WorldEval:
    if wid not in svc.evals:
        raise HTTPException(404, f"no evaluation for {wid} (no truth or geo seen)")
    return svc.evals[wid]


@app.get("/worlds/{wid}/eval")
async def window(wid: str):
    """Returns the numbers over the last WINDOW_S seconds."""
    ev = _ev(wid)
    return {
        "wid": wid,
        "window_s": ev.window_s,
        **{lv: ev.summary(lv) for lv in ("world", "geo", "pred", "still")},
        "hidden_count": count_stats([d for _, d in ev.samples["hidden"]["all"]]),
    }


@app.get("/worlds/{wid}/eval/report")
async def report(wid: str):
    """Returns the numbers over the whole run."""
    return {"wid": wid, **_ev(wid).report()}


@app.post("/worlds/{wid}/eval/reset")
async def reset(wid: str):
    """Starts world wid's evaluation again."""
    svc.evals.pop(wid, None)
    return {"wid": wid, "reset": True}


def main() -> None:
    run_app("blade_evaluator.main:app", ports.EVALUATOR)
