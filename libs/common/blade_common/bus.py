"""NATS helpers. Bus messages are JSON Envelopes; on binary subjects (frames.<sid>) the envelope is
the `Blade-Env` header and the body is the blob."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from typing import Any

import nats
from nats.aio.client import Client as NATS
from nats.aio.msg import Msg
from nats.js import JetStreamContext
from nats.js.api import KeyValueConfig
from nats.js.kv import KeyValue

from .contracts import Envelope

ENV_HEADER = "Blade-Env"


def now() -> float:
    return time.time()


async def connect(name: str, url: str | None = None) -> NATS:
    """Connects to NATS (NATS_URL, or the local server) and keeps reconnecting for as long as the service runs."""
    url = url or os.environ.get("NATS_URL", "nats://127.0.0.1:4222")
    # every service connects at the same moment at startup, and NATS can take a few seconds to answer
    return await nats.connect(url, name=name, connect_timeout=10, max_reconnect_attempts=-1, reconnect_time_wait=1.0)


async def close(nc: NATS) -> None:
    """Sends what is still queued and disconnects, giving up on the queue after 3 s."""
    try:
        await asyncio.wait_for(nc.drain(), 3)
    except Exception:
        with contextlib.suppress(Exception):
            await nc.close()


async def publish(nc: NATS, subject: str, env: Envelope, blob: bytes | None = None) -> None:
    """Publishes an envelope as the message body, or, with a blob, the blob as the body and the envelope as a header."""
    text = env.model_dump_json(exclude_none=True)
    if blob is None:
        await nc.publish(subject, text.encode())
    else:
        await nc.publish(subject, blob, headers={ENV_HEADER: text})


def decode(msg: Msg) -> tuple[Envelope, bytes | None]:
    """Returns the envelope of a message and its blob (None when the message has no binary body)."""
    if msg.headers and ENV_HEADER in msg.headers:
        return Envelope.model_validate_json(msg.headers[ENV_HEADER]), msg.data
    return Envelope.model_validate_json(msg.data), None


def stamp(env: Envelope, stage: str, t_in: float, t_out: float | None = None) -> Envelope:
    """Records when a stage got (t_in) and sent (t_out, default now) the message in env.ts. Returns env."""
    env.ts[stage] = [round(t_in, 6), round(t_out if t_out is not None else now(), 6)]
    return env


def forward(src: Envelope, data: dict, stage: str, t_in: float) -> Envelope:
    """Returns the envelope for the next subject: the same ids and timings as src, a new payload, this stage stamped."""
    env = Envelope(sid=src.sid, frame=src.frame, wid=src.wid, ts=dict(src.ts), data=data)
    return stamp(env, stage, t_in)


def json_bytes(obj: Any) -> bytes:
    """Returns obj as compact JSON bytes."""
    return json.dumps(obj, separators=(",", ":")).encode()


async def kv_bucket(js: JetStreamContext, name: str, ttl: float | None = None) -> KeyValue:
    """Returns the JetStream key-value bucket `name`, creating it (with ttl, s) when it does not exist yet."""
    try:
        return await js.key_value(name)
    except Exception:
        return await js.create_key_value(KeyValueConfig(bucket=name, history=1, ttl=ttl))


async def kv_read(kv: KeyValue, prefix: str = "") -> dict[str, dict]:
    """Returns every entry of a key-value bucket whose key starts with prefix, its value parsed as JSON. Entries that
    are not JSON are left out."""
    out = {}
    try:
        keys = await kv.keys()
    except Exception:  # an empty bucket raises instead of returning no keys
        return out
    for k in keys:
        if k.startswith(prefix):
            with contextlib.suppress(Exception):
                entry = await kv.get(k)
                if entry.value:
                    out[k] = json.loads(entry.value)
    return out
