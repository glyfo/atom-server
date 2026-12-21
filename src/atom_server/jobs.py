#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 GLYFO LABS LLC
"""Asynchronous jobs for the Atom Server: submit, ask, download, cancel.

An image or a render is not one long request any more. `submit` returns an id at once, the work runs in a thread of its own, the
state and the progress can be read at any time, and the result is a file that a client can download in parts and check against its
SHA-256. A retry that carries the same idempotency key gets the same job and not a new one. This module imports nothing of the
server, so that its tests need no server.
"""
from __future__ import annotations

import hashlib
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FINAL_STATES = ("succeeded", "failed", "cancelled")


class JobError(RuntimeError):
    """A job could not be asked for, or its result is not there."""

    def __init__(self, message: str, status: int = 400, code: str = "job_error") -> None:
        super().__init__(message)
        self.status, self.code = status, code


@dataclass
class JobResult:
    """What a runner returns: the file that is the result, what it is, and a small record that goes with it."""

    path: Path
    media_type: str
    record: dict[str, Any] = field(default_factory=dict)


class Job:
    def __init__(self, job_id: str, kind: str, request_id: str, key: str | None, deadline_seconds: float) -> None:
        self.id, self.kind, self.request_id, self.key = job_id, kind, request_id, key
        self.state = "queued"
        self.created_at = time.time()
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.deadline_seconds = deadline_seconds
        self.progress: dict[str, Any] = {}
        self.error: dict[str, str] | None = None
        self.result: dict[str, Any] | None = None
        self.result_path: Path | None = None
        self.cancel = threading.Event()
        self._heartbeat = time.monotonic()

    # -- what the runner calls -----------------------------------------------------------------------------------------------
    def running(self) -> None:
        if self.state == "queued":
            self.state, self.started_at = "running", time.time()
        self._heartbeat = time.monotonic()

    def report(self, completed: float | None = None, detail: str = "", **extra: Any) -> None:
        """Say how far the work is. It is also the heartbeat: a job that stays silent for too long is failed by the sweep."""
        self._heartbeat = time.monotonic()
        update = {"detail": detail, **extra}
        if completed is not None:
            update["completed"] = round(max(0.0, min(1.0, completed)), 4)
        self.progress = update

    def check_cancelled(self) -> None:
        if self.cancel.is_set():
            raise JobCancelled()

    # -- what the server shows -----------------------------------------------------------------------------------------------
    def eta_seconds(self) -> float | None:
        completed = self.progress.get("completed")
        if self.state != "running" or not isinstance(completed, (int, float)) or completed <= 0 or self.started_at is None:
            return None
        elapsed = time.time() - self.started_at
        return round(elapsed * (1 - completed) / completed, 1)

    def to_dict(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "id": self.id, "kind": self.kind, "state": self.state, "request_id": self.request_id, "created_at": round(self.created_at, 3),
            "started_at": round(self.started_at, 3) if self.started_at else None, "finished_at": round(self.finished_at, 3) if self.finished_at else None,
            "progress": dict(self.progress), "eta_seconds": self.eta_seconds(),
            # how long it waited in the queue and how long the work took: the time of the node is `run_seconds`, and `queue_seconds` is what a client that asked several pictures at once waited
            "queue_seconds": round(self.started_at - self.created_at, 1) if self.started_at else None,
            "run_seconds": round((self.finished_at or time.time()) - self.started_at, 1) if self.started_at else None,
        }
        if self.error:
            value["error"] = dict(self.error)
        if self.result:
            value["result"] = dict(self.result)
        return value


class JobCancelled(Exception):
    """The runner stops because the job was cancelled."""


Runner = Callable[[Job, Path], JobResult]


class JobTable:
    def __init__(self, directory: Path, *, ttl_seconds: float = 3600.0, stall_seconds: float = 1800.0) -> None:
        self.directory, self.ttl_seconds, self.stall_seconds = directory, ttl_seconds, stall_seconds
        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        self._by_key: dict[tuple[str, str], str] = {}
        self._threads: dict[str, threading.Thread] = {}
        directory.mkdir(parents=True, exist_ok=True)

    # -- submit --------------------------------------------------------------------------------------------------------------
    def submit(self, kind: str, runner: Runner, *, request_id: str, key: str | None = None, deadline_seconds: float = 900.0) -> tuple[Job, bool]:
        """Start a job and return it with `True`, or return the job that already has this idempotency key with `False`."""
        with self._lock:
            if key is not None and (kind, key) in self._by_key:
                existing = self._jobs.get(self._by_key[(kind, key)])
                if existing is not None and existing.state not in ("failed", "cancelled"):
                    return existing, False
            job = Job("job-" + uuid.uuid4().hex[:16], kind, request_id, key, deadline_seconds)
            self._jobs[job.id] = job
            if key is not None:
                self._by_key[(kind, key)] = job.id
            thread = threading.Thread(target=self._run, args=(job, runner), name=f"atom-{job.id}", daemon=True)
            self._threads[job.id] = thread
        thread.start()
        return job, True

    def _run(self, job: Job, runner: Runner) -> None:
        workspace = self.directory / job.id
        workspace.mkdir(parents=True, exist_ok=True)
        try:
            result = runner(job, workspace)
            if job.state in FINAL_STATES:  # the sweep or a cancel already ended it; the work that finished late is thrown away
                return
            digest = hashlib.sha256()
            with result.path.open("rb") as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(block)
            job.result_path = result.path
            job.result = {"bytes": result.path.stat().st_size, "sha256": digest.hexdigest(), "media_type": result.media_type, **result.record}
            job.state = "succeeded"
        except JobCancelled:
            if job.state not in FINAL_STATES:
                job.state = "cancelled"
        except Exception as error:  # noqa: BLE001 - the job records any failure of its runner
            if job.state not in FINAL_STATES:
                job.state, job.error = "failed", {"code": getattr(error, "code", "runner_failed"), "message": str(error)[:2000]}
        finally:
            if job.finished_at is None:
                job.finished_at = time.time()

    # -- ask -----------------------------------------------------------------------------------------------------------------
    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def recent(self, limit: int = 50) -> list[Job]:
        """The jobs that the table still holds, newest first."""
        with self._lock:
            return sorted(self._jobs.values(), key=lambda job: job.created_at, reverse=True)[:max(1, min(limit, 200))]

    def active(self) -> list[Job]:
        with self._lock:
            return [job for job in self._jobs.values() if job.state in ("queued", "running")]

    def cancel(self, job_id: str) -> Job:
        job = self.get(job_id)
        if job is None:
            raise JobError("Job not found", 404, "job_not_found")
        if job.state in FINAL_STATES:
            return job
        job.cancel.set()
        if job.state == "queued":
            job.state, job.finished_at = "cancelled", time.time()
        return job

    def result_file(self, job_id: str) -> tuple[Job, Path]:
        job = self.get(job_id)
        if job is None:
            raise JobError("Job not found", 404, "job_not_found")
        if job.state != "succeeded" or job.result_path is None or not job.result_path.is_file():
            raise JobError(f"The job is {job.state} and has no result", 409, "job_not_ready")
        return job, job.result_path

    # -- keep it tidy --------------------------------------------------------------------------------------------------------
    def sweep(self, now: float | None = None) -> dict[str, list[str]]:
        """Fail the jobs that ran past their deadline or went silent, and forget the finished ones after their time to live."""
        now = time.time() if now is None else now
        monotonic = time.monotonic()
        report: dict[str, list[str]] = {"timed_out": [], "stalled": [], "expired": []}
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            if job.state == "running" and job.started_at is not None and now - job.started_at > job.deadline_seconds:
                job.cancel.set()
                job.state, job.finished_at, job.error = "failed", now, {"code": "timeout", "message": f"the job ran for more than {job.deadline_seconds:.0f} s"}
                report["timed_out"].append(job.id)
            elif job.state == "running" and monotonic - job._heartbeat > self.stall_seconds:
                job.cancel.set()
                job.state, job.finished_at, job.error = "failed", now, {"code": "stalled", "message": f"no sign of life for {self.stall_seconds:.0f} s"}
                report["stalled"].append(job.id)
            elif job.state in FINAL_STATES and job.finished_at is not None and now - job.finished_at > self.ttl_seconds:
                with self._lock:
                    self._jobs.pop(job.id, None)
                    if job.key is not None and self._by_key.get((job.kind, job.key)) == job.id:
                        del self._by_key[(job.kind, job.key)]
                shutil.rmtree(self.directory / job.id, ignore_errors=True)
                report["expired"].append(job.id)
        return report


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """The first and the last byte of a single `Range: bytes=a-b` request, or None when there is no range. Raises when it cannot be served."""
    if not header:
        return None
    if not header.startswith("bytes=") or "," in header:
        raise JobError("Only one byte range can be served", 416, "range_not_satisfiable")
    start_text, _, end_text = header[len("bytes="):].partition("-")
    try:
        if start_text == "":
            length = int(end_text)
            start, end = max(0, size - length), size - 1
        else:
            start, end = int(start_text), (int(end_text) if end_text else size - 1)
    except ValueError as error:
        raise JobError("The range is not valid", 416, "range_not_satisfiable") from error
    if start >= size or end < start:
        raise JobError("The range is outside the result", 416, "range_not_satisfiable")
    return start, min(end, size - 1)
