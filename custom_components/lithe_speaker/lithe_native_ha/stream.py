"""Bounded read-only SSE recovery for the replacement control plane.

Blocking TLS/HTTP parsing runs in one executor worker per watcher, never on HA's
event loop. A loop-side deadline guard interrupts the active socket; the worker
is retired before cancellation finishes or another connection is opened.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import http.client
import json
import math
import random
import re
import socket
import threading
import time
from typing import Any, AsyncIterator

from .client import (
    CooldownError, IdentityMismatchError, MAX_RESPONSE_BYTES, NativeClientError,
    UnauthorizedError, _PinnedHTTPSConnection,
)

MAX_LINE_BYTES = 65536
_BOOT = re.compile(r"^[0-9a-f]{32}$")
_SCHEMA = re.compile(r"^1\.[0-9]+$")


class StreamProtocolError(NativeClientError):
    """The stream cannot establish a current state baseline."""


def validate_snapshot(state: Any) -> dict[str, Any]:
    if not isinstance(state, dict):
        raise StreamProtocolError("State must be an object")
    if (type(state.get("api_version")) is not int or state["api_version"] != 1
        or not isinstance(state.get("schema_version"), str) or not _SCHEMA.fullmatch(state["schema_version"])
        or not isinstance(state.get("boot_id"), str) or not _BOOT.fullmatch(state["boot_id"])
        or type(state.get("revision")) is not int or not 0 <= state["revision"] < 2**64
        or state.get("backend") not in ("simulated", "uart")
        or type(state.get("hardware_connected")) is not bool
        or (state["backend"] == "simulated" and state["hardware_connected"])
        or not isinstance(state.get("settings"), dict)):
        raise StreamProtocolError("Invalid state version, cursor or backend")
    return state


@dataclass(frozen=True, slots=True)
class SSEFrame:
    event_id: str
    payload: dict[str, Any]


class SSEParser:
    """Only complete frames are dispatched; pending data at EOF is rejected."""

    def __init__(self) -> None:
        self.event_id = ""
        self.event_type = ""
        self.data: list[str] = []
        self.data_bytes = 0

    def feed(self, raw: bytes) -> SSEFrame | None:
        if len(raw) > MAX_LINE_BYTES or not raw.endswith(b"\n"):
            raise StreamProtocolError("SSE line is oversized or incomplete")
        try:
            line = raw.decode("utf-8").removesuffix("\n").removesuffix("\r")
        except UnicodeDecodeError as error:
            raise StreamProtocolError("Invalid SSE encoding") from error
        if line == "":
            if not self.data and not self.event_id and not self.event_type:
                return None
            if not self.data:
                raise StreamProtocolError("SSE frame has no data")
            try:
                payload = json.loads("\n".join(self.data), parse_constant=_reject_constant)
            except (ValueError, RecursionError) as error:
                raise StreamProtocolError("Invalid SSE JSON") from error
            if not isinstance(payload, dict) or not isinstance(payload.get("type"), str):
                raise StreamProtocolError("SSE payload must have a type")
            if self.event_type and payload["type"] != self.event_type:
                raise StreamProtocolError("SSE type does not match payload")
            frame = SSEFrame(self.event_id, payload)
            self.__init__()
            return frame
        if line.startswith(":"):
            return None
        field, found, value = line.partition(":")
        if not found:
            raise StreamProtocolError("Malformed SSE line")
        value = value.removeprefix(" ")
        if field == "id":
            self.event_id = value
        elif field == "event":
            self.event_type = value
        elif field == "data":
            self.data_bytes += len(value.encode("utf-8")) + (1 if self.data else 0)
            if len(self.data) >= 4 or self.data_bytes > MAX_RESPONSE_BYTES:
                raise StreamProtocolError("SSE frame exceeds data bound")
            self.data.append(value)
        else:
            raise StreamProtocolError("Unsupported SSE field")
        return None

    def finish(self) -> None:
        if self.event_id or self.event_type or self.data:
            raise StreamProtocolError("Incomplete SSE frame at EOF")


def _reject_constant(value: str) -> None:
    raise ValueError("Non-JSON numeric constant")


class StreamCursor:
    def __init__(self) -> None:
        self.boot = ""
        self.revision = 0
        self.ready = False

    def accept(self, frame: SSEFrame) -> dict[str, Any]:
        state = validate_snapshot(frame.payload.get("snapshot"))
        if frame.event_id != f"{state['boot_id']}:{state['revision']}":
            raise StreamProtocolError("SSE ID disagrees with state")
        if not self.ready:
            if frame.payload["type"] != "snapshot":
                raise StreamProtocolError("Initial event must be a snapshot")
            if state["boot_id"] == self.boot and state["revision"] < self.revision:
                raise StreamProtocolError("Reconnect regressed within the same boot")
        elif state["boot_id"] != self.boot or state["revision"] <= self.revision:
            raise StreamProtocolError("Stale event or changed boot within stream")
        self.boot, self.revision, self.ready = state["boot_id"], state["revision"], True
        return state


@dataclass(frozen=True, slots=True)
class StateUpdate:
    available: bool
    generation: int
    reason: str
    state: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class WatchOptions:
    retry_min: float = 0.25
    retry_max: float = 5.0
    idle_timeout: float = 45.0

    def validate(self) -> None:
        values = (self.retry_min, self.retry_max, self.idle_timeout)
        if (any(type(x) not in (int, float) or not math.isfinite(x) for x in values)
            or not 0.01 <= self.retry_min <= self.retry_max <= 30
            or not 0.1 <= self.idle_timeout <= 120):
            raise ValueError("Invalid watch deadlines/backoff")


class EventStream:
    def __init__(self, client: Any, options: WatchOptions) -> None:
        self.client, self.options = client, options
        self.conn = _PinnedHTTPSConnection(client.host, client.port, f"{client.device_id}.local",
                                           client.fingerprint, client.timeout)
        self.response: http.client.HTTPResponse | None = None
        self.socket: socket.socket | None = None
        self.lock = threading.Lock()
        self.deadline = time.monotonic() + client.timeout
        self.baseline_deadline: float | None = None
        self.abort_reason = ""
        self.streaming = False

    def abort(self, reason: str) -> None:
        with self.lock:
            if not self.abort_reason:
                self.abort_reason = reason
            sock = self.socket or self.conn.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def check_deadline(self) -> None:
        with self.lock:
            now = time.monotonic()
            reason = ""
            if self.baseline_deadline is not None and now >= self.baseline_deadline:
                reason = "snapshot_timeout"
            elif now >= self.deadline:
                reason = "idle_timeout" if self.streaming else "request_timeout"
        if reason:
            self.abort(reason)

    def baseline_ready(self) -> None:
        with self.lock:
            self.baseline_deadline = None

    def frames(self):
        if not self.client.token:
            raise UnauthorizedError("Bearer token is not configured")
        self.conn.request("GET", "/v1/events", headers={
            "Authorization": f"Bearer {self.client.token}", "Accept": "text/event-stream"})
        self.socket = self.conn.sock
        self.response = resp = self.conn.getresponse()
        if resp.status != 200:
            # Admission status/Retry-After are already authenticated headers.
            # Do not let a stalled or truncated error body hide a revocation
            # and turn a terminal 401 into endless transport retries.
            self.client._raise_http_error(resp, b"")
        media = resp.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        if media != "text/event-stream":
            raise StreamProtocolError("Unexpected SSE Content-Type")
        with self.lock:
            self.streaming = True
            self.deadline = time.monotonic() + self.options.idle_timeout
            self.baseline_deadline = self.deadline
        if self.socket is not None:
            self.socket.settimeout(self.options.idle_timeout)
        parser = SSEParser()
        while True:
            self.check_deadline()
            if self.abort_reason:
                raise TimeoutError("Event stream stopped")
            raw = resp.readline(MAX_LINE_BYTES + 1)
            if self.abort_reason:
                raise TimeoutError("Event stream stopped")
            if not raw:
                parser.finish()
                return
            with self.lock:
                self.deadline = time.monotonic() + self.options.idle_timeout
            frame = parser.feed(raw)
            if frame is not None:
                yield frame

    def close(self) -> None:
        try:
            if self.response is not None:
                self.response.close()
        finally:
            self.conn.close()


async def watch_state(client: Any, options: WatchOptions | None = None) -> AsyncIterator[StateUpdate]:
    options = options or WatchOptions()
    options.validate()
    if not client.token:
        raise UnauthorizedError("Bearer token is not configured")
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    stop = threading.Event()
    lock = threading.Lock()
    active: EventStream | None = None
    pending: tuple | None = None
    scheduled = False

    def flush() -> None:
        nonlocal pending, scheduled
        with lock:
            item, pending, scheduled = pending, None, False
        if item is not None:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(item)

    def publish(update: StateUpdate, error: Exception | None = None, finished: bool = False) -> None:
        nonlocal pending, scheduled
        with lock:
            pending = (update, error, finished)
            if not scheduled:
                scheduled = True
                loop.call_soon_threadsafe(flush)

    def worker() -> None:
        nonlocal active
        cursor = StreamCursor()
        generation, backoff = 0, options.retry_min
        while not stop.is_set():
            generation += 1
            publish(StateUpdate(False, generation, "connecting"))
            session = EventStream(client, options)
            with lock:
                active = session
            ready_at = None
            failure: Exception | None = None
            reason = "disconnected"
            try:
                if stop.is_set():
                    break
                cursor.ready = False
                for frame in session.frames():
                    if stop.is_set():
                        break
                    state = cursor.accept(frame)
                    session.baseline_ready()
                    if ready_at is None:
                        ready_at = time.monotonic()
                    publish(StateUpdate(True, generation, "snapshot", state))
            except (IdentityMismatchError, UnauthorizedError) as error:
                failure = error
                reason = "identity_mismatch" if isinstance(error, IdentityMismatchError) else "unauthorized"
            except (NativeClientError, OSError, http.client.HTTPException, ValueError) as error:
                # A socket's own deadline can win the race with the async
                # guard; classify it from the same absolute phase deadline.
                session.check_deadline()
                failure = error
                reason = session.abort_reason or ("invalid_stream" if isinstance(error, StreamProtocolError) else "disconnected")
            finally:
                try:
                    session.close()
                finally:
                    with lock:
                        active = None
            if stop.is_set():
                break
            terminal = isinstance(failure, (IdentityMismatchError, UnauthorizedError))
            if not terminal:
                reason = session.abort_reason or reason
            publish(StateUpdate(False, generation, reason), failure if terminal else None, terminal)
            if terminal:
                return
            if ready_at is not None and time.monotonic() - ready_at >= options.idle_timeout:
                backoff = options.retry_min
            delay = backoff * random.uniform(1, 1.25)
            if isinstance(failure, CooldownError):
                delay = max(delay, min(failure.retry_after_seconds, 86400))
            if stop.wait(delay):
                break
            backoff = min(backoff * 2, options.retry_max)
        publish(StateUpdate(False, generation, "stopped"), finished=True)

    def run_worker() -> None:
        try:
            worker()
        except Exception as error:
            # An unexpected local failure must terminate instead of leaving
            # the async consumer waiting forever for a worker that has exited.
            publish(StateUpdate(False, 1, "client_error"), error, True)

    # A long-lived room subscription must not occupy HA's shared executor.
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lithe-state")
    task = loop.run_in_executor(executor, run_worker)

    async def guard() -> None:
        while not task.done():
            with lock:
                session = active
            if session is not None:
                session.check_deadline()
            await asyncio.sleep(0.02)

    monitor = asyncio.create_task(guard())
    try:
        while True:
            update, error, finished = await queue.get()
            yield update
            if error is not None:
                raise error
            if finished:
                return
    finally:
        stop.set()
        with lock:
            session = active
        if session is not None:
            session.abort("stopped")
        monitor.cancel()
        try:
            await monitor
        except asyncio.CancelledError:
            pass
        try:
            await asyncio.shield(task)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
