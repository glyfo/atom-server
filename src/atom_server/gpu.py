#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 GLYFO LABS LLC
"""Admission control that gives image inference priority over queued GPU work."""
from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any


class Lease:
    """The right to use the GPU for one operation, for a limited time. Releasing it twice is harmless."""

    def __init__(self, kind: str, owner: str, seconds: float) -> None:
        self.kind, self.owner = kind, owner
        self.started_at = time.monotonic()
        self.expires_at = self.started_at + seconds
        self.released = False
        self.expired = False


class GpuAdmissionGate:
    """Give images priority and prevent GPU workloads from overlapping them.

    A running GPU operation is allowed to finish. Once an image is queued, new
    text, motion, and HyperFrames GPU work waits; the image starts as soon as
    current GPU work drains. CPU-only HyperFrames work does not use this gate.

    Every operation holds a lease with a time limit. A lease that is not released in time is released by `sweep_expired`, so that one
    operation that never ends cannot keep the GPU from everything else for ever.
    """

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._image_waiters = 0
        self._active_images = 0
        self._active_background = 0
        self._leases: list[Lease] = []

    def _grant(self, kind: str, owner: str, seconds: float) -> Lease:
        lease = Lease(kind, owner, seconds)
        self._leases.append(lease)
        return lease

    def release(self, lease: Lease) -> None:
        with self._condition:
            if lease.released:
                return
            lease.released = True
            if lease.kind == "image":
                self._active_images -= 1
            else:
                self._active_background -= 1
            self._leases = [item for item in self._leases if item is not lease]
            self._condition.notify_all()

    @contextmanager
    def image(self, owner: str = "", seconds: float = 1800.0) -> Iterator[Lease]:
        with self._condition:
            self._image_waiters += 1
            try:
                while self._active_images or self._active_background:
                    self._condition.wait(timeout=5)
                    self._sweep_locked()
                self._active_images += 1
                lease = self._grant("image", owner, seconds)
            finally:
                self._image_waiters -= 1
                self._condition.notify_all()
        try:
            yield lease
        finally:
            self.release(lease)

    @contextmanager
    def background(self, owner: str = "", seconds: float = 4 * 3600.0 + 300.0) -> Iterator[Lease]:
        with self._condition:
            while self._image_waiters or self._active_images:
                self._condition.wait(timeout=5)
                self._sweep_locked()
            self._active_background += 1
            lease = self._grant("background", owner, seconds)
        try:
            yield lease
        finally:
            self.release(lease)

    def _sweep_locked(self, now: float | None = None) -> list[Lease]:
        now = time.monotonic() if now is None else now
        expired = [lease for lease in self._leases if not lease.released and now >= lease.expires_at]
        for lease in expired:
            lease.expired = True
            lease.released = True
            if lease.kind == "image":
                self._active_images -= 1
            else:
                self._active_background -= 1
        if expired:
            self._leases = [lease for lease in self._leases if not lease.released]
            self._condition.notify_all()
        return expired

    def sweep_expired(self, now: float | None = None) -> list[Lease]:
        """Release the leases whose time is over and return them, so that the caller can log and cancel the work that held them."""
        with self._condition:
            return self._sweep_locked(now)

    def status(self) -> dict[str, Any]:
        with self._condition:
            now = time.monotonic()
            return {
                "queued_images": self._image_waiters,
                "active_images": self._active_images,
                "active_background_gpu_jobs": self._active_background,
                "holders": [{"kind": lease.kind, "owner": lease.owner, "held_seconds": round(now - lease.started_at, 1), "expires_in_seconds": round(lease.expires_at - now, 1)} for lease in self._leases],
            }


class GpuSampler:
    """Capture bounded interval samples for one request without logging content."""

    def __init__(self, capture: Callable[[], dict[str, Any]], interval_seconds: float = 0.5) -> None:
        self.capture = capture
        self.interval_seconds = interval_seconds
        self.samples: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _capture(self) -> None:
        try:
            sample = self.capture()
        except Exception:
            return
        if isinstance(sample, dict) and sample.get("available"):
            self.samples.append(sample)

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            self._capture()

    def __enter__(self) -> GpuSampler:
        self._capture()
        self._thread = threading.Thread(target=self._run, name="atom-gpu-sampler", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=max(2.0, self.interval_seconds * 2))
        self._capture()
