"""Which model runs a stream in "auto" mode. Each model package says in model.yaml (`scale`) at what object size it
works: {object_m, min_px, max_px}, the pixels an object of object_m metres at the rangefinder point takes at the
model's input. The routing (an ordered set of models, optional per-model overrides of min_px / max_px) is what the
operator sets; the first model whose range holds the frame runs it, and none runs it when no range does."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import NamedTuple

from pydantic import BaseModel, Field, field_validator

from .ground import px_on_target
from .package import ModelPackage

OBJECT_M = 1.8  # a standing soldier: the default reference object of a model without scale.object_m
MARGIN = 0.15
HOLD_S = 1.0


class Entry(BaseModel):
    model: str
    min_px: float | None = Field(default=None, ge=0, description="overrides scale.min_px of model.yaml")
    max_px: float | None = Field(default=None, ge=0, description="overrides scale.max_px of model.yaml")


class Routing(BaseModel):
    """The body of PUT /routing and what KV "routing" holds. Whether a range is empty depends on model.yaml, so
    PUT /routing checks that against the packages."""

    models: list[Entry] = []
    # the running model keeps the stream while its range, widened by this fraction, holds it
    margin: float = Field(default=MARGIN, ge=0, lt=1)
    # a model (or none) takes over only after the frame stays outside the running one this long
    hold_s: float = Field(default=HOLD_S, ge=0)

    @field_validator("models")
    @classmethod
    def _once(cls, models: list[Entry]) -> list[Entry]:
        if len({e.model for e in models}) != len(models):
            raise ValueError("a model is listed twice")
        return models


def scale_range(pkg: ModelPackage, entry: Entry) -> tuple[float, float, float]:
    """Returns (object_m, min_px, max_px) of a model in the routing: the entry's override, else model.yaml, else
    open."""
    sc = pkg.scale
    lo = entry.min_px if entry.min_px is not None else sc.get("min_px")
    hi = entry.max_px if entry.max_px is not None else sc.get("max_px")
    return float(sc.get("object_m", OBJECT_M)), float(lo or 0.0), math.inf if hi is None else float(hi)


def describe(routing: Routing, packages: dict[str, ModelPackage]) -> dict:
    """Returns the routing as GET /routing shows it: each model with the range it runs in and where that comes from."""
    out = []
    for e in routing.models:
        pkg = packages.get(e.model)
        row: dict = {"model": e.model, "loaded": pkg is not None}
        if pkg is not None:
            obj, lo, hi = scale_range(pkg, e)
            row |= {
                "object_m": obj,
                "min_px": lo,
                "max_px": None if math.isinf(hi) else hi,
                "yaml": {"min_px": pkg.scale.get("min_px"), "max_px": pkg.scale.get("max_px")},
                "overridden": e.min_px is not None or e.max_px is not None,
            }
        out.append(row)
    return {"models": out, "margin": routing.margin, "hold_s": routing.hold_s}


@dataclass
class Choice:
    model: str | None
    px: float | None  # the reference object's size at the input of the frame's first model


@dataclass
class _Stream:
    choice: Choice
    pending: tuple[str | None, float] | None = None  # (model, since when) the frame points to instead of the running


class _Fit(NamedTuple):
    model: str
    px: float  # the model's reference object in this frame, px at its input
    lo: float
    hi: float


def _fits(routing: Routing, packages: dict[str, ModelPackage], tel: dict, img_w: int, img_h: int) -> list[_Fit]:
    """Returns, for each loaded model of the routing in order, how big its reference object is in this frame and the
    range the model works in."""
    fits = []
    for e in routing.models:
        pkg = packages.get(e.model)
        if pkg is not None:
            obj, lo, hi = scale_range(pkg, e)
            fits.append(_Fit(e.model, px_on_target(tel, obj, pkg.imgsz_max, img_w, img_h), lo, hi))
    return fits


class Router:
    """Per stream state of the auto choice: which model runs, and what is waiting to replace it."""

    def __init__(self):
        self.streams: dict[str, _Stream] = {}

    def forget(self, sid: str) -> None:
        self.streams.pop(sid, None)

    def current(self, sid: str) -> Choice | None:
        s = self.streams.get(sid)
        return s.choice if s else None

    def choose(
        self, routing: Routing, packages: dict[str, ModelPackage], sid: str, tel: dict, img_w: int, img_h: int, t: float
    ) -> Choice:
        """Returns the model that runs this frame of stream sid (None: no model covers its scale)."""
        fits = _fits(routing, packages, tel, img_w, img_h)
        s = self.streams.get(sid)
        if not fits or math.isnan(fits[0].px):  # nothing to run, or no laser range: the last choice stays
            return s.choice if s else Choice(fits[0].model if fits else None, None)
        first = next((f.model for f in fits if f.lo <= f.px <= f.hi), None)
        if s is None:
            s = self.streams[sid] = _Stream(Choice(first, fits[0].px))
            return s.choice
        s.choice = self._settle(s, routing, fits, first, t)
        return s.choice

    @staticmethod
    def _settle(s: _Stream, routing: Routing, fits: list[_Fit], first: str | None, t: float) -> Choice:
        """Returns the stream's next choice: the running model stays while its range, widened by the margin, holds the
        frame; another (or none) takes over after the frame has pointed to it for hold_s."""
        by_model = {f.model: f for f in fits}
        running = s.choice.model
        if running in by_model:
            f = by_model[running]
            if f.lo * (1 - routing.margin) <= f.px <= f.hi * (1 + routing.margin):
                s.pending = None
                return Choice(running, f.px)
        elif first is None and running is None:  # still no model for the scene
            s.pending = None
            return Choice(None, fits[0].px)
        if s.pending is None or s.pending[0] != first:
            s.pending = (first, t)
        if t - s.pending[1] >= routing.hold_s:
            s.pending = None
            return Choice(first, by_model[first].px if first else fits[0].px)
        return Choice(running, by_model[running].px if running in by_model else fits[0].px)  # still waiting
