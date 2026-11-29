"""Localisation error against sim truth for objects inside the camera footprint: `geo` (every georef
point) and `world` (every active world object). Greedy matching inside a per-group gate;
CEP50 / CEP90 = median / 90th percentile. `pred`: a world object's 30 s prediction against where its unit really is
30 s later, in view or not; `still`: the same against the place it was last seen, the guess without prediction.
`hidden`: the count of each "~N hidden" badge (as the frontend groups them) minus the true units there."""

from __future__ import annotations

import math
from collections import OrderedDict, defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

import numpy as np

from blade_common.contracts import Vec2
from blade_common.util import inside, near_groups

GATE_M = {"soldier": 10.0, "tank": 20.0, "military_vehicle": 20.0}
# sim truth class -> detector group; the game sends tanks as tracked_vehicle
TRUTH_GROUP = {
    "soldier": "soldier",
    "tank": "tank",
    "tracked_vehicle": "tank",
    "wheeled_vehicle": "military_vehicle",
    "military_vehicle": "military_vehicle",
    "apc": "military_vehicle",
    "truck": "military_vehicle",
}
PRED_S = 30.0  # the prediction horizon checked
PRED_EVERY_S = 1.0  # at most one prediction per object this often
PRED_LATE_S = 1.0  # a prediction checked later than this after it is due is dropped: the unit has moved on
HIDDEN_LINK_M = 30.0  # as the frontend's badges: hidden objects this close, directly or through others, share one
HIDDEN_MIN = 2  # objects in a badge


class Placed(NamedTuple):
    key: Any
    grp: str
    xy: Vec2


class Pair(NamedTuple):
    truth_key: Any
    est_key: Any
    err: float  # m


@dataclass
class _DuePrediction:
    due: float  # world time the prediction is for
    tid: int
    grp: str
    oid: str
    predicted: Vec2
    last_seen: Vec2


@dataclass
class PredictionCheck:
    grp: str
    tid: int
    oid: str
    pred_err: float  # m
    still_err: float  # m
    true_xy: Vec2
    predicted: Vec2


def match(truth: list[Placed], est: list[Placed]) -> tuple[list[Pair], set[int], set[int]]:
    """Nearest pairs first, same group, within GATE_M."""
    cands = []
    for ti, t in enumerate(truth):
        for ei, e in enumerate(est):
            if t.grp == e.grp:
                d = math.dist(t.xy, e.xy)
                if d <= GATE_M.get(t.grp, 15.0):
                    cands.append((d, ti, ei))
    used_t, used_e, pairs = set(), set(), []
    for d, ti, ei in sorted(cands):
        if ti not in used_t and ei not in used_e:
            used_t.add(ti)
            used_e.add(ei)
            pairs.append(Pair(truth[ti].key, est[ei].key, d))
    return pairs, set(range(len(truth))) - used_t, set(range(len(est))) - used_e


def cep(errs: Sequence[float]) -> tuple[float | None, float | None]:
    if not len(errs):
        return None, None
    c50, c90 = np.percentile(np.asarray(errs, dtype=float), [50, 90])
    return round(float(c50), 2), round(float(c90), 2)


def count_stats(diffs: Sequence[float]) -> dict:
    """Share exact, share off by at most one, and mean of badge count minus true count."""
    n = len(diffs)
    if not n:
        return {"n": 0}
    return {
        "n": n,
        "exact": round(sum(d == 0 for d in diffs) / n, 3),
        "within_1": round(sum(abs(d) <= 1 for d in diffs) / n, 3),
        "mean_diff": round(sum(diffs) / n, 2),
    }


def hidden_badges(objs: list[dict], truth: list[Vec2]) -> list[tuple[list[dict], int]]:
    """The "~N hidden" badges, each with the true units near it."""
    hidden = [o for o in objs if o.get("state") == "stale" and o.get("hidden")]
    out = []
    for g in near_groups(hidden, HIDDEN_LINK_M):
        if len(g) >= HIDDEN_MIN:
            out.append((g, sum(any(math.dist(xy, o["xy"]) <= HIDDEN_LINK_M for o in g) for xy in truth)))
    return out


class StreamTruth:
    def __init__(self):
        self.frames: OrderedDict[int, list[Placed]] = OrderedDict()  # frame -> units of a group the detector has
        self.footprint: list | None = None

    def add_truth(self, rec: dict) -> None:
        self.frames[int(rec["frame"])] = [
            Placed(int(o["id"]), grp, (float(o["pos_asl"][0]), float(o["pos_asl"][1])))
            for o in rec["objs"]
            if (grp := TRUTH_GROUP.get(o.get("cls", "")))
        ]
        while len(self.frames) > 120:
            self.frames.popitem(last=False)

    def known(self, frame: int | None = None) -> list[Placed]:
        if not self.frames:
            return []
        if frame is None:
            return next(reversed(self.frames.values()))
        best = max((f for f in self.frames if f <= frame), default=None)
        return self.frames[best] if best is not None else []

    def in_view(self, frame: int | None = None) -> list[Placed]:
        fp = self.footprint
        return [u for u in self.known(frame) if inside(fp, *u.xy)] if fp else []


class WorldEval:
    def __init__(self, wid: str, window_s: float = 30.0):
        self.wid = wid
        self.window_s = window_s
        self.samples: dict[str, dict[str, deque]] = defaultdict(lambda: defaultdict(deque))  # level -> grp -> (t, err)
        self.totals: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
        self.detect = defaultdict(lambda: [0, 0])  # grp -> [matched, in view], cumulative
        self.pending: list[_DuePrediction] = []
        self.predicted: dict[str, float] = {}  # oid -> `last` of its latest kept prediction

    def add(self, level: str, grp: str, err: float, t: float) -> None:
        self.samples[level][grp].append((t, err))
        self.totals[level][grp].append(err)

    def forecast(self, o: dict, tid: int) -> None:
        p = next((p for p in o.get("pred") or [] if p["dt_s"] == PRED_S), None)
        if p is None or o["last"] - self.predicted.get(o["oid"], -math.inf) < PRED_EVERY_S:
            return
        self.predicted[o["oid"]] = o["last"]
        self.pending.append(_DuePrediction(o["last"] + PRED_S, tid, o["grp"], o["oid"], tuple(p["xy"]), tuple(o["xy"])))

    def check(self, t: float, truth: dict[int, Vec2]) -> list[PredictionCheck]:
        out, keep = [], []
        for p in self.pending:
            if p.due > t:
                keep.append(p)
            elif t - p.due <= PRED_LATE_S and p.tid in truth:
                txy = truth[p.tid]
                check = PredictionCheck(
                    p.grp, p.tid, p.oid, math.dist(p.predicted, txy), math.dist(p.last_seen, txy), txy, p.predicted
                )
                self.add("pred", p.grp, check.pred_err, t)
                self.add("still", p.grp, check.still_err, t)
                out.append(check)
        self.pending = keep
        return out

    def trim(self, t: float) -> None:
        for level in self.samples.values():
            for q in level.values():
                while q and t - q[0][0] > self.window_s:
                    q.popleft()

    def summary(self, level: str = "world") -> dict[str, dict]:
        out = {}
        for grp, q in self.samples[level].items():
            c50, c90 = cep([e for _, e in q])
            out[grp] = {"n": len(q), "cep50_m": c50, "cep90_m": c90}
        return out

    def report(self) -> dict:
        rep = {}
        for level, groups in self.totals.items():
            if level != "hidden":
                rep[level] = {g: dict(zip(("cep50_m", "cep90_m"), cep(e)), n=len(e)) for g, e in groups.items()}
        rep["hidden_count"] = count_stats(self.totals["hidden"]["all"])
        rep["detection"] = {
            g: {"matched": m, "in_view": v, "rate": round(m / v, 3) if v else None} for g, (m, v) in self.detect.items()
        }
        return rep
