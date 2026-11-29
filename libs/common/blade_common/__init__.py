"""Shared code for every blade service: message contract, NATS helpers, timing, KLV, diag."""

from .contracts import Envelope

__all__ = ["Envelope"]
