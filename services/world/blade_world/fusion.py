"""World objects from per-stream tracks: a constant-velocity Kalman filter per object on the ground plane,
updated with R = sigma^2 from georef. Soldiers match soldiers; all vehicle classes match each other.

A new track (sid, tid) is matched, nearest pair first, to:
  1. stitch:     an object this stream lost at most STITCH_GAP_S ago, inside the Kalman gate;
  2. merge:      an object another stream of this world sees now, inside the Kalman gate;
  3. reacquire:  an object unseen for longer, within REACQUIRE_M (growing by REACQUIRE_GROWTH m/s if it moved);
  4. otherwise a new object.
An object this stream still tracks is never a candidate. Vehicle objects closer than DUPLICATE_M merge.
An object is tentative until CONFIRM_N observations (not published; dropped if unseen for STITCH_GAP_S).
A stale object becomes hidden once a working camera (one the detector runs a model on) has watched its spot for
LOOK_S without finding it, and stays hidden until seen again; otherwise it is only out of view.
The reported sigma is floored at SIGMA_FLOOR x the measurement sigma: one camera's errors are correlated.
A moving object gets straight-line predictions after HORIZONS_S: the filter's covariance without process noise
(ACCEL would grow it to kilometres) plus MANEUVER x the distance travelled."""

from __future__ import annotations

import itertools
import math
from collections import Counter, deque
from typing import Literal

import numpy as np

from blade_common.contracts import Prediction, Vec2, WorldObject
from blade_common.util import inside

STITCH_GAP_S = 2.0
SEEN_NOW_S = 1.0  # another stream saw the object this recently: a merge candidate
GATE_CHI2 = 9.21  # 99 % gate in 2-D
MAX_GATE_M = {"soldier": 12.0, "tank": 25.0, "military_vehicle": 25.0}
ACCEL = {"soldier": 1.0, "tank": 3.0, "military_vehicle": 4.0}  # process noise, m/s^2
START_SPEED_SIGMA = {"soldier": 2.0, "tank": 8.0, "military_vehicle": 10.0}  # initial speed sigma, m/s
SIGMA_FLOOR = 0.5
POSE = {"soldier_standing": "standing", "soldier_kneeling": "kneeling", "soldier_prone": "prone"}
EVENT_MERGE_M = 15.0

VEHICLES = {"tank", "military_vehicle"}
STILL_TRACKED_S = {"soldier": 0.25}  # vehicles: only within the same frame
REACQUIRE_M = {"soldier": 3.0, "vehicle": 8.0}  # for an object standing still
REACQUIRE_GROWTH = {"soldier": 2.5, "vehicle": 12.0}  # m/s the radius grows for a moving one
REACQUIRE_MAX_M = {"soldier": 15.0, "vehicle": 50.0}
STILL_V = 1.0  # m/s: slower counts as standing still
DUPLICATE_M = 2.5  # vehicle centres this close are one vehicle ...
DUPLICATE_FRAMES = 3  # ... once both have been seen together this many frames
CONFIRM_N = 5  # observations before an object is published
HORIZONS_S = (30.0, 60.0)
MANEUVER = 0.1  # 1-sigma spread of a prediction, share of the distance travelled
PRED_VMAX = {"soldier": 7.0, "vehicle": 30.0}  # m/s: faster is the filter catching up with a jump (seek, ID switch)
LOOK_S = 3.0  # a working camera watches a stale object's spot this long before it counts as hidden
VIEW_FRESH_S = 1.0  # a camera's last footprint counts as where it looks now for this long
NO_MODEL = "none"  # the detector's model on an auto stream at a scale no model covers


def match_class(grp: str) -> str:
    """Returns the class objects are matched within: "vehicle" for every vehicle group, else the group."""
    return "vehicle" if grp in VEHICLES else grp


def larger_sigma(P: np.ndarray, i: int) -> float:
    """Returns the larger 1-sigma of the pair i, i+1 of a covariance: position (i=0) or velocity (i=2)."""
    return math.sqrt(max(P[i, i], P[i + 1, i + 1]))


class FusedObject:
    """One object of the world: a constant-velocity Kalman filter (state x = [x, y, vx, vy], covariance P, at time t)
    fed by every track matched to it."""

    def __init__(self, oid: str, grp: str, xy: Vec2, sigma: float, t: float):
        self.oid, self.grp, self.key = oid, grp, match_class(grp)
        self.reset(xy, sigma, t)
        self.last_sigma = sigma
        self.z: float | None = None
        self.first = self.last = t
        self.n = 0
        self.seen_by: dict[str, float] = {}  # sid -> last time
        self.tracks: dict[tuple[str, int], float] = {}  # (sid, tid) -> last time
        self.poses: deque[str] = deque(maxlen=15)
        self.recent_grps: deque[str] = deque(maxlen=30)  # the most common one is the object's group
        self.history: deque[tuple[float, float, float]] = deque(maxlen=600)  # (t, x, y)
        self.state: Literal["active", "stale"] = "active"
        self.hidden = False
        self.looked: float | None = None  # since when a working camera watches its spot while it is stale
        self.confirmed = False

    def predicted(self, t: float, accel: float | None = None) -> tuple[np.ndarray, np.ndarray]:
        """Returns the filter's state and covariance moved on to t (accel: the process noise, default by group)."""
        dt = max(t - self.t, 0.0)
        F = np.eye(4)
        F[0, 2] = F[1, 3] = dt
        q = (ACCEL.get(self.grp, 2.0) if accel is None else accel) ** 2
        G = np.array([[dt * dt / 2, 0], [0, dt * dt / 2], [dt, 0], [0, dt]])
        return F @ self.x, F @ self.P @ F.T + q * (G @ G.T)

    def gate(self, xy: Vec2, sigma: float, t: float) -> float | None:
        """Returns the squared Mahalanobis distance of a measurement from the object, or None outside the gate."""
        x, P = self.predicted(t)
        d = np.asarray(xy) - x[:2]
        if math.hypot(*d) > MAX_GATE_M.get(self.grp, 20.0):
            return None
        S = P[:2, :2] + np.eye(2) * sigma * sigma
        m = float(d @ np.linalg.solve(S, d))
        return m if m <= GATE_CHI2 else None

    @property
    def speed(self) -> float:
        return math.hypot(self.x[2], self.x[3])

    @property
    def vel_sigma(self) -> float:
        return larger_sigma(self.P, 2)

    def forecast(self) -> list[Prediction] | None:
        """Returns straight-line predictions HORIZONS_S after the last update, or None when the object is not
        clearly moving."""
        if not max(STILL_V, 2 * self.vel_sigma) <= self.speed <= PRED_VMAX.get(self.key, 30.0):
            return None
        out = []
        for dt in HORIZONS_S:
            x, P = self.predicted(self.t + dt, accel=0.0)
            s = math.hypot(max(larger_sigma(P, 0), SIGMA_FLOOR * self.last_sigma), MANEUVER * self.speed * dt)
            out.append(Prediction(dt_s=dt, xy=(round(float(x[0]), 2), round(float(x[1]), 2)), sigma_m=round(s, 2)))
        return out

    def reacquire_radius(self, t: float) -> float:
        """Returns how far from its last position the object may be found again at t."""
        base = REACQUIRE_M.get(self.key, 5.0)
        if self.speed < STILL_V:
            return base
        return min(base + REACQUIRE_GROWTH.get(self.key, 5.0) * (t - self.last), REACQUIRE_MAX_M.get(self.key, 20.0))

    def reacquire_score(self, xy: Vec2, t: float) -> float | None:
        """Returns how well a new track at xy fits the object, on the gate's scale (0 .. GATE_CHI2), or None when it
        is too far."""
        d, rad = math.dist(xy, self.x[:2]), self.reacquire_radius(t)
        return GATE_CHI2 * (d / rad) ** 2 if d <= rad else None

    def reset(self, xy: Vec2, sigma: float, t: float) -> None:
        """Starts the filter again at this measurement, standing still."""
        v0 = START_SPEED_SIGMA.get(self.grp, 5.0) ** 2
        self.x = np.array([xy[0], xy[1], 0.0, 0.0])
        self.P = np.diag([sigma * sigma, sigma * sigma, v0, v0])
        self.t = t

    def update(self, xy: Vec2, z: float | None, sigma: float, t: float) -> None:
        """Feeds one measurement (sigma: its 1-sigma, m) into the filter; the object is active again."""
        x, P = self.predicted(t)
        if math.dist(xy, x[:2]) > 3 * MAX_GATE_M.get(self.grp, 20.0):  # an ID switch: restart
            self.reset(xy, sigma, t)
            x, P = self.x, self.P
        H = np.zeros((2, 4))
        H[0, 0] = H[1, 1] = 1
        S = H @ P @ H.T + np.eye(2) * sigma * sigma
        K = P @ H.T @ np.linalg.inv(S)
        self.x = x + K @ (np.asarray(xy) - x[:2])
        self.P = (np.eye(4) - K @ H) @ P
        self.t, self.last_sigma, self.z = t, sigma, z
        self.last = t
        self.n += 1
        self.state, self.hidden, self.looked = "active", False, None
        self.history.append((round(t, 3), round(float(self.x[0]), 2), round(float(self.x[1]), 2)))

    def saw_as(self, grp: str) -> None:
        """Records the group the detector gave it now; the object takes its most common group."""
        self.recent_grps.append(grp)
        self.grp = Counter(self.recent_grps).most_common(1)[0][0]

    def absorb(self, other: FusedObject) -> None:
        """Takes over another object that turned out to be this one."""
        for k, ts in other.tracks.items():
            self.tracks[k] = max(ts, self.tracks.get(k, ts))
        for s, ts in other.seen_by.items():
            self.seen_by[s] = max(ts, self.seen_by.get(s, ts))
        if other.last > self.last:
            self.x, self.P, self.t, self.last_sigma, self.z = other.x, other.P, other.t, other.last_sigma, other.z
            self.last, self.state, self.hidden = other.last, other.state, other.hidden
        self.n += other.n
        self.confirmed = self.confirmed or other.confirmed
        self.first = min(self.first, other.first)
        self.poses.extend(other.poses)
        for g in other.recent_grps:
            self.saw_as(g)
        self.history = deque(sorted([*self.history, *other.history]), maxlen=self.history.maxlen)

    @property
    def sigma(self) -> float:
        return max(larger_sigma(self.P, 0), SIGMA_FLOOR * self.last_sigma)

    def model(self) -> WorldObject:
        """Returns the object as published on the bus."""
        pose = Counter(self.poses).most_common(1)[0][0] if self.poses else None
        xy = (round(float(self.x[0]), 2), round(float(self.x[1]), 2))
        return WorldObject(
            oid=self.oid,
            grp=self.grp,
            pose=pose,
            xy=xy,
            z=None if self.z is None else round(self.z, 2),
            vel=(round(float(self.x[2]), 2), round(float(self.x[3]), 2)),
            vel_sigma=round(self.vel_sigma, 2),
            pred=self.forecast(),
            sigma_m=round(self.sigma, 2),
            n_obs=self.n,
            seen_by=sorted(self.seen_by),
            tracks=sorted(self.tracks),
            first=self.first,
            last=self.last,
            state=self.state,
            hidden=self.hidden,
        )


class World:
    """The fused objects and events of one world, fed by its streams' georef points."""

    def __init__(
        self,
        wid: str,
        stale_s: float = 3.0,
        expire_s: float = 600.0,
        event_ttl_s: float = 5.0,
        event_classes: set[str] | None = None,
        confirm_n: int | None = None,
    ):
        self.wid = wid
        self.confirm_n = CONFIRM_N if confirm_n is None else confirm_n
        self.stale_s, self.expire_s, self.event_ttl_s = stale_s, expire_s, event_ttl_s
        self.event_classes = event_classes or {"explosion", "tank_fire"}
        self.objects: dict[str, FusedObject] = {}
        self.by_track: dict[tuple[str, int], str] = {}
        self.events: dict[str, dict] = {}
        self.counts: deque[tuple[float, Counter]] = deque()  # (t, active objects per group)
        self.merged: list[str] = []  # absorbed oids, not yet published
        self.close_frames: Counter = Counter()  # (oid, oid) -> frames both were seen within DUPLICATE_M
        self.views: dict[str, tuple[float, list]] = {}  # sid -> (t, footprint) of a camera the detector runs a model on
        self._ids = itertools.count(1)
        self._eids = itertools.count(1)
        self.stats = Counter()

    def _score(
        self, o: FusedObject, sid: str, xy: Vec2, sigma: float, t: float, present: set
    ) -> tuple[float, str] | None:
        """Returns (score, kind) for matching a new track of stream sid to object o, or None when it cannot be o."""
        if self._watched_by(o, sid, t, present):
            return None
        mine = o.seen_by.get(sid)
        others = [s for s, ts in o.seen_by.items() if s != sid and t - ts <= SEEN_NOW_S]
        if mine is not None and t - mine <= STITCH_GAP_S:
            kind, m = "stitch", o.gate(xy, sigma, t)
        elif others:
            kind, m = "merge", o.gate(xy, sigma, t)
        elif t - o.last > STITCH_GAP_S:
            kind, m = "reacquire", o.reacquire_score(xy, t)
        else:
            return None
        return None if m is None else (m, kind)

    def _watched_by(self, o: FusedObject, sid: str, t: float, present: set) -> bool:
        """Returns whether stream sid still tracks o, so a new track of it must be another object."""
        window = STILL_TRACKED_S.get(o.key, 0.0)
        return any(s == sid and ((s, tid) in present or t - ts < window) for (s, tid), ts in o.tracks.items())

    def look(self, sid: str, footprint: list, model: str | None, t: float) -> None:
        """Records where a stream's camera looks now, when the detector runs a model on it (footprint points above
        the horizon are left out)."""
        poly = [p for p in footprint if p]
        if model and model != NO_MODEL and len(poly) >= 3:
            self.views[sid] = (t, poly)
        else:
            self.views.pop(sid, None)

    def _hides(self, o: FusedObject, t: float) -> bool:
        """Times how long a working camera has watched the stale object's spot. Returns True when it has just
        become hidden."""
        if not any(t - vt <= VIEW_FRESH_S and inside(poly, *o.x[:2]) for vt, poly in self.views.values()):
            o.looked = None
            return False
        o.looked = t if o.looked is None else o.looked
        o.hidden = t - o.looked >= LOOK_S
        return o.hidden

    def observe(self, sid: str, pts: list[dict], t: float) -> tuple[list[FusedObject], list[dict]]:
        """Matches one frame's georef points of stream sid to the world's objects and updates them. Returns (the
        confirmed objects that changed, the new events)."""
        events = []
        tracked = []
        for p in pts:
            if not p.get("xyz"):
                continue
            if p["cls"] in self.event_classes:
                e = self._event(sid, p, t)
                if e:
                    events.append(e)
            elif p.get("tid") is not None:
                tracked.append(p)
        present = {(sid, int(p["tid"])) for p in tracked}
        known = [p for p in tracked if self.by_track.get((sid, int(p["tid"]))) in self.objects]
        fresh = [p for p in tracked if p not in known]

        taken: set[str] = {self.by_track[(sid, int(p["tid"]))] for p in known}
        pairs = []
        for i, p in enumerate(fresh):
            key, xy, sigma = match_class(p["grp"]), (p["xyz"][0], p["xyz"][1]), self._sigma(p)
            for oid, o in self.objects.items():
                if o.key == key and oid not in taken:
                    hit = self._score(o, sid, xy, sigma, t, present)
                    if hit:
                        pairs.append((hit[0], i, oid, hit[1]))
        assigned: dict[int, str] = {}
        for _, i, oid, kind in sorted(pairs):  # nearest pair first
            if i not in assigned and oid not in taken:
                assigned[i] = oid
                taken.add(oid)
                self.stats[kind] += 1
        for i, p in enumerate(fresh):
            oid = assigned.get(i)
            if oid is None:
                oid = f"w-{next(self._ids):04d}"
                self.objects[oid] = FusedObject(oid, p["grp"], (p["xyz"][0], p["xyz"][1]), self._sigma(p), t)
                self.stats["new"] += 1
            self.by_track[(sid, int(p["tid"]))] = oid

        changed: dict[str, FusedObject] = {}
        for p in tracked:
            key = (sid, int(p["tid"]))
            o = self.objects[self.by_track[key]]
            o.update((p["xyz"][0], p["xyz"][1]), p["xyz"][2], self._sigma(p), t)
            o.seen_by[sid] = t
            o.tracks[key] = t
            o.saw_as(p["grp"])
            if p["cls"] in POSE:
                o.poses.append(POSE[p["cls"]])
            changed[o.oid] = o
        self._dedupe(changed)
        for o in changed.values():
            o.confirmed = o.confirmed or o.n >= self.confirm_n
        return [o for oid, o in changed.items() if oid in self.objects and o.confirmed], events

    def published(self) -> list[FusedObject]:
        """Returns the objects past confirmation: the ones the map shows."""
        return [o for o in self.objects.values() if o.confirmed]

    @staticmethod
    def _sigma(p: dict) -> float:
        """Returns a georef point's 1-sigma, m (3 when it has none, at least 0.3)."""
        return max(float(p.get("sigma_m") or 3.0), 0.3)

    def _dedupe(self, changed: dict[str, FusedObject]) -> None:
        """Merges vehicle objects closer than DUPLICATE_M into the older one."""
        for o in list(changed.values()):
            if o.key != "vehicle" or o.oid not in self.objects:
                continue
            for p in list(self.objects.values()):
                if p is o or p.key != "vehicle" or p.oid not in self.objects:
                    continue
                pair = tuple(sorted((o.oid, p.oid)))
                if math.dist(o.x[:2], p.x[:2]) > DUPLICATE_M:
                    self.close_frames.pop(pair, None)
                    continue
                if p.oid in changed:  # both seen now: wait DUPLICATE_FRAMES frames
                    self.close_frames[pair] += 1
                    if self.close_frames[pair] < DUPLICATE_FRAMES:
                        continue
                keep, drop = (o, p) if (o.first, o.oid) <= (p.first, p.oid) else (p, o)
                keep.absorb(drop)
                for k in drop.tracks:
                    self.by_track[k] = keep.oid
                del self.objects[drop.oid]
                changed.pop(drop.oid, None)
                changed[keep.oid] = keep
                self.close_frames.pop(pair, None)
                if drop.confirmed:  # a tentative one was never published
                    self.merged.append(drop.oid)
                self.stats["dedupe"] += 1
                o = keep

    def take_merged(self) -> list[str]:
        """Returns the oids absorbed since the last call (published as forgotten)."""
        out, self.merged = self.merged, []
        return out

    def forget_all(self) -> list[str]:
        """Drops what every stream saw (a replay went back: all of it happens later). Returns the published oids
        dropped."""
        sids = (
            {s for o in self.objects.values() for s in o.seen_by}
            | {k[0] for k in self.by_track}
            | {e["sid"] for e in self.events.values()}
        )
        return [oid for sid in sorted(sids) for oid in self.forget(sid)]

    def forget(self, sid: str) -> list[str]:
        """Drops the objects only stream sid saw, and its tracks from the others. Returns the published oids dropped."""
        dropped = []
        for oid, o in list(self.objects.items()):
            if set(o.seen_by) <= {sid}:
                del self.objects[oid]
                if o.confirmed:
                    dropped.append(oid)
            else:
                o.seen_by.pop(sid, None)
                o.tracks = {k: v for k, v in o.tracks.items() if k[0] != sid}
        self.by_track = {k: v for k, v in self.by_track.items() if k[0] != sid and v in self.objects}
        self.close_frames = Counter(
            {k: v for k, v in self.close_frames.items() if k[0] in self.objects and k[1] in self.objects}
        )
        self.events = {eid: e for eid, e in self.events.items() if e["sid"] != sid}
        self.views.pop(sid, None)
        return dropped

    def _event(self, sid: str, p: dict, t: float) -> dict | None:
        """Returns a new event for an event-class point, or None when it repeats a recent one nearby."""
        xy = (p["xyz"][0], p["xyz"][1])
        for e in self.events.values():
            if e["kind"] == p["cls"] and t - e["t"] < e["ttl_s"] and math.dist(e["xy"], xy) < EVENT_MERGE_M:
                e["seen"] = t
                return None
        e = {
            "eid": f"e-{next(self._eids):05d}",
            "kind": p["cls"],
            "xy": [round(xy[0], 2), round(xy[1], 2)],
            "z": p["xyz"][2],
            "t": t,
            "ttl_s": self.event_ttl_s,
            "sid": sid,
            "seen": t,
        }
        self.events[e["eid"]] = e
        return {k: v for k, v in e.items() if k != "seen"}

    def sweep(self, t: float) -> tuple[list[FusedObject], list[str]]:
        """Ages the world to t: objects go stale, hidden or expire. Returns (the objects that went stale or hidden,
        the expired oids)."""
        changed, expired, gone = [], [], False
        for oid, o in list(self.objects.items()):
            if not o.confirmed:
                if t - o.last > STITCH_GAP_S:  # a false positive: drop it, nobody saw it
                    del self.objects[oid]
                    self.stats["dropped"] += 1
                    gone = True
            elif t - o.last > self.expire_s:
                expired.append(oid)
                del self.objects[oid]
            else:
                if t - o.last > self.stale_s and o.state == "active":
                    o.state = "stale"
                    if o.speed < STILL_V:
                        o.x[2:] = 0.0
                    changed.append(o)
                if o.state == "stale" and not o.hidden and self._hides(o, t) and o not in changed:
                    changed.append(o)
        if expired or gone:
            self.by_track = {k: v for k, v in self.by_track.items() if v in self.objects}
            self.close_frames = Counter(
                {k: v for k, v in self.close_frames.items() if k[0] in self.objects and k[1] in self.objects}
            )
        for eid in [e for e, ev in self.events.items() if t - ev["seen"] > ev["ttl_s"]]:
            del self.events[eid]
        return changed, expired

    def smoothed_counts(self, t: float, window_s: float = 0.5) -> dict[str, float]:
        """Returns the active objects per group, median over the last window_s."""
        self.counts.append((t, Counter(o.grp for o in self.published() if o.state == "active")))
        while self.counts and t - self.counts[0][0] > window_s:
            self.counts.popleft()
        groups = {g for _, c in self.counts for g in c}
        return {g: float(np.median([c.get(g, 0) for _, c in self.counts])) for g in sorted(groups)}
