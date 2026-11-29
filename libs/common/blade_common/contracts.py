"""The message contract: one envelope for every bus message, one payload model per subject
(frames.<sid>, detections.<sid>, geo.<sid>, world.<wid>.objects, alerts.<wid>, worlds.<wid>, clusters.<wid>, ...).
sid (a drone's stream) and wid (a world) are ids the backend picks; people pick the names (tel.drone, tel.mission).
`python -m blade_common.contracts` writes contracts/*.schema.json."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import GenerateJsonSchema

Vec2 = tuple[float, float]
Vec3 = tuple[float, float, float]
Box = tuple[float, float, float, float]  # x1, y1, x2, y2 in tel.image pixels
Severity = Literal["info", "notice", "warning"]


class _Open(BaseModel):
    """Records that come from the game: keep fields we do not model."""

    model_config = ConfigDict(extra="allow")


class Envelope(BaseModel):
    sid: str | None = None
    frame: int | None = None
    wid: str | None = None
    ts: dict[str, float | list[float]] = Field(
        default_factory=dict,
        description="capture: epoch s; every stage appends [t_in, t_out] under its own name, on its own clock; "
        "media (replays only): the frame's tel.t_capture in the recording, or its arrival if it has none, "
        "epoch s; the world model runs a replayed stream on this clock",
    )
    data: dict[str, Any] = Field(default_factory=dict)

    def stamp_s(self, name: str) -> float | None:
        """Returns the single-time stamp `name` (capture or media), or None when the envelope has none."""
        v = self.ts.get(name)
        return v if isinstance(v, int | float) else None


class Camera(_Open):
    pos_asl: Vec3
    right: Vec3 = Field(description="unit vector")
    up: Vec3 = Field(description="unit vector, towards the top of the image")
    forward: Vec3 = Field(description="unit vector along the optical axis")
    hfov_deg: float
    vfov_deg: float


class ImageSize(_Open):
    w: int
    h: int


class Tel(_Open):
    """Arma's tel record, as the mission emits it, plus what the uplink adds (drone, mission, t_capture)."""

    frame: int = Field(description="full diag_frameNo")
    t_game: float | None = None
    t_real: float | None = None
    drone: str | None = Field(
        default=None,
        description="the drone's name (uplink --drone; ingest may add -2, -3 when "
        "another uplink already flies under it)",
    )
    mission: str | None = Field(
        default=None,
        description="the mission's name (uplink --mission): drones of one mission on one map share a world",
    )
    t_capture: float | None = Field(default=None, description="epoch s when the uplink grabbed the frame")
    camera: Camera
    laser_range_m: float | None = None
    image: ImageSize
    scene: str | None = None
    map: str = Field(description="Arma's worldName in lower case: the maps/ package")
    seed: int | None = None
    location_id: int | None = None


class SpawnRecord(_Open):
    id: int
    cls: str
    classname: str | None = None
    frame: int | None = None
    pos_asl: Vec3 | None = None
    dir_deg: float | None = None
    bbox_min: Vec3 | None = None
    bbox_max: Vec3 | None = None


class EventRecord(_Open):
    frame: int | None = None
    t_game: float | None = None
    kind: str
    data: Any = None


class JpegInfo(BaseModel):
    w: int
    h: int


class FrameData(BaseModel):
    tel: Tel
    jpeg: JpegInfo


class TruthObject(_Open):
    id: int
    cls: str = Field(description="as in the unit's spawn record: soldier, tracked_vehicle, ...")
    pos_asl: Vec3
    dir_deg: float | None = None
    vel: Vec3 | None = None
    stance: str | None = Field(default=None, description="soldiers only: STAND | CROUCH | PRONE")


class TruthData(BaseModel):
    frame: int
    t_game: float | None = None
    objs: list[TruthObject]


class Det(BaseModel):
    tid: int | None = Field(default=None, description="track id, per stream; None for an untracked box")
    cls: str
    grp: str
    conf: float
    box: Box


class DetectionsData(BaseModel):
    model: str = Field(description="name@version")
    img: tuple[int, int] = Field(description="pixel space of the boxes = tel.image")
    dets: list[Det]
    tel: Tel = Field(description="passed through so georef needs no second subscription")


class GeoPoint(BaseModel):
    tid: int | None = None
    cls: str
    grp: str
    conf: float
    xyz: Vec3 | None = Field(default=None, description="ground point in Arma map metres (ASL); None if the ray missed")
    sigma_m: float | None = None


class GeoData(BaseModel):
    camera: Vec3
    footprint: list[Vec2 | None] = Field(description="ground under the 4 image corners: TL, TR, BR, BL")
    centre: Vec3 | None = None
    range_check_m: float | None = Field(default=None, description="|axis hit distance - laser range|")
    gsd_m: float | None = Field(default=None, description="ground metres per pixel at the image centre")
    pts: list[GeoPoint]
    map: str = Field(description="map the drone is on; pts are in its metres")
    model: str | None = Field(
        default=None,
        description='the detector model that ran on the frame; "none": an auto stream at a scale no model covers',
    )


class Prediction(BaseModel):
    dt_s: float = Field(description="horizon after `last`, s")
    xy: Vec2
    sigma_m: float = Field(description="1-sigma radius of the predicted position, m")


class WorldObject(BaseModel):
    oid: str
    grp: str
    pose: str | None = None
    xy: Vec2
    z: float | None = None
    vel: Vec2 | None = Field(default=None, description="m/s, map east / north")
    vel_sigma: float | None = Field(default=None, description="1-sigma of the velocity, m/s")
    pred: list[Prediction] | None = Field(default=None, description="straight-line prediction; only for moving objects")
    sigma_m: float | None = None
    n_obs: int
    seen_by: list[str]
    tracks: list[tuple[str, int]] = Field(default_factory=list, description="(sid, tid) pairs behind this object")
    first: float = Field(
        description="world clock, s: the wall clock live; in a replay the time the stream joined "
        "plus the recording time played since"
    )
    last: float = Field(description="world clock, s")
    state: Literal["active", "stale"] = Field(description="stale: not seen for a few seconds; remembered until expired")
    hidden: bool = Field(default=False, description="stale, and a working camera watched its spot without finding it")


class WorldObjectsData(BaseModel):
    objects: list[WorldObject] = Field(default_factory=list, description="upserts")
    expired: list[str] = Field(default_factory=list, description="oids removed from the world")
    forgotten: list[str] = Field(
        default_factory=list,
        description="oids removed without losing contact: merged into another object, or "
        "dropped because their replay went back in time",
    )
    counts: dict[str, float] | None = Field(default=None, description="active objects per group, median over ~0.5 s")
    t: float | None = Field(
        default=None, description="world clock when published, s: stands still while a replay is paused"
    )
    map: str = Field(description="map of this world: set by its first drone; it moves when its drones are quiet")


class WorldEvent(BaseModel):
    eid: str
    kind: str
    xy: Vec2
    z: float | None = None
    t: float
    ttl_s: float
    sid: str


class WorldEventsData(BaseModel):
    events: list[WorldEvent]


class Alert(BaseModel):
    """An attention cue for the operator. It never recommends an action or a target."""

    aid: str
    rule: str
    severity: Severity
    title: str
    explanation: str
    objects: list[str] = Field(default_factory=list)
    confidence: float | None = None
    xy: Vec2 | None = None
    t: float
    state: Literal["active", "cleared"] = "active"


class AlertsData(BaseModel):
    alerts: list[Alert]


class Cluster(BaseModel):
    """Objects close to each other, whatever their class. Not an alert: it says what is where, nothing more."""

    cid: str = Field(description="stays the same while the members change a little")
    objects: list[str] = Field(description="oids")
    composition: dict[str, int] = Field(description="objects per group")
    centre: Vec2
    hull: list[Vec2] = Field(description="convex outline, map metres, counter-clockwise")
    area_m2: float
    vel: Vec2 | None = Field(default=None, description="mean m/s of the members that have one, map east / north")


class ClustersData(BaseModel):
    clusters: list[Cluster]
    t: float | None = Field(default=None, description="world clock, s")


class TruthMatch(BaseModel):
    truth_id: int
    grp: str
    xy: Vec2
    oid: str | None = None
    err_m: float | None = None
    in_view: bool = Field(default=True, description="False: no drone sees it; shown on the map, not scored")


class GroupEval(BaseModel):
    n: int
    cep50_m: float | None = None
    cep90_m: float | None = None
    detected: int = 0
    in_view: int = 0


class PredictionEval(BaseModel):
    n: int
    cep50_m: float | None = Field(default=None, description="30 s prediction against where the unit really was")
    cep90_m: float | None = None
    still_cep50_m: float | None = Field(
        default=None, description="the place it was last seen against the same: no prediction"
    )
    still_cep90_m: float | None = None


class HiddenCountEval(BaseModel):
    n: int = Field(description="badge samples (each badge, each evaluation)")
    exact: float | None = Field(default=None, description="share where the badge's count is the true count")
    within_1: float | None = Field(default=None, description="share off by at most one")
    mean_diff: float | None = Field(default=None, description="mean of badge count minus true count: + too many")


class EvalData(BaseModel):
    window_s: float
    groups: dict[str, GroupEval]
    prediction: dict[str, PredictionEval] = Field(default_factory=dict, description="per group, over window_s")
    hidden_count: HiddenCountEval | None = Field(
        default=None, description='"~N hidden" badges against the true units there'
    )
    truth: list[TruthMatch] = Field(
        description="true positions of every known object: the ones in view with their "
        "world match, the others with in_view false"
    )
    false_objects: list[str] = Field(default_factory=list, description="active world objects with no truth nearby")


class WorldInfo(BaseModel):
    """A world and the names behind its ids, published by ingest as worlds.<wid> when it starts, when a drone joins
    and when it ends; GET /worlds?mission= on ingest lists a mission's live ones."""

    wid: str
    mission: str = Field(description="the mission's name; a replay's is the recorded one")
    map: str
    kind: Literal["live", "replay"]
    started: float = Field(description="epoch s")
    ended: float | None = Field(
        default=None, description="epoch s; set once, in the world's last message: services drop it"
    )
    drones: dict[str, str] = Field(default_factory=dict, description="sid -> the drone's name")
    previous: dict[str, str] = Field(
        default_factory=dict,
        description="sid -> the sid the same drone (mission and name) had before, whose settings it takes",
    )


class StreamDiag(BaseModel):
    fps_in: float = 0.0
    fps_out: float = 0.0
    clock_ms: float | None = Field(
        default=None, description="min(arrival - capture) over 1 s: network delay + clock offset"
    )
    queue: int = 0
    dropped: int = 0
    skipped: int = Field(default=0, description="frames taken without running a model: none covers the scene's scale")
    latency_ms: float | None = None


class DiagData(BaseModel):
    service: str
    instance: str | None = None
    streams: dict[str, StreamDiag] = Field(default_factory=dict)


SUBJECTS: dict[str, type[BaseModel]] = {
    "envelope": Envelope,
    "tel": Tel,
    "frames": FrameData,
    "truth": TruthData,
    "registry": SpawnRecord,
    "events": EventRecord,
    "detections": DetectionsData,
    "geo": GeoData,
    "world.objects": WorldObjectsData,
    "world.events": WorldEventsData,
    "alerts": AlertsData,
    "clusters": ClustersData,
    "eval": EvalData,
    "worlds": WorldInfo,
    "diag": DiagData,
}


class _SentSchema(GenerateJsonSchema):
    """Schemas of the messages as the services send them: with exclude_none, so a field that is None is left out.
    A field is required unless its default is None (hidden=False or objects=[] are always sent)."""

    def field_is_required(self, field: Any, total: bool) -> bool:
        s = field["schema"]
        return s["type"] != "default" or s.get("default") is not None or "default_factory" in s


def schemas() -> dict[str, dict]:
    """Returns the JSON schema of every subject's payload, by subject."""
    return {name: model.model_json_schema(schema_generator=_SentSchema) for name, model in SUBJECTS.items()}


def write_schemas(out: Path) -> list[Path]:
    """Writes contracts/<subject>.schema.json for every subject into out. Returns the files written."""
    out.mkdir(parents=True, exist_ok=True)
    for name, schema in schemas().items():
        (out / f"{name}.schema.json").write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n")
    return [out / f"{name}.schema.json" for name in SUBJECTS]


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[3] / "contracts"
    for p in write_schemas(target):
        print(p)
