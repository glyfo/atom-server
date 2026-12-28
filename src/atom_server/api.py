from __future__ import annotations

import base64
import hashlib
import json
import math
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import config as _config
from . import audio as _audio
from . import deployment as _deployment
from . import power as _power
from . import status as _status
from . import system as _system
from .gpu import GpuAdmissionGate, GpuSampler
from .hyperframes import HyperFramesServiceError, HyperFramesServiceManager
from .jobs import Job, JobCancelled, JobError, JobResult, JobTable, parse_range
from .media_artifacts import MediaArtifactError, MediaArtifactStore, MAX_ARTIFACT_BYTES, CHUNK_BYTES
from .voice_runtime import VoiceRuntimeError, VoiceRuntimeManager, transcript_srt


def run_hyperframes_render(server: AtomHTTPServer, value: dict, owner: str = "", cancel: threading.Event | None = None, on_start: Callable[[], None] | None = None) -> dict:
    """Render a HyperFrames project on this server. One media render runs at a time, and a GPU render also excludes image and video work."""
    provider = value.get("provider", "remote.cpu")
    started = time.monotonic()
    samples: list[dict[str, Any]] = []
    finished = threading.Event()

    def sample_gpu() -> None:
        while not finished.is_set():
            sample = _system.capture_gpu_sample(server.workspace)
            if sample.get("available"):
                samples.append(sample)
            finished.wait(_config.GPU_SAMPLE_INTERVAL_SECONDS)

    sampler = threading.Thread(target=sample_gpu, daemon=True)
    try:
        if provider == "remote.gpu":
            minimum_free = max(
                int(server.config.get("gpu", {}).get("minimum_free_memory_mb", 1024)),
                int(server.config.get("gpu", {}).get("image_reserve_memory_mb", 2304)),
            )
        # One media render at a time; GPU renders also exclude image/video inference.
        with server.media_render_lock:
            if cancel is not None and cancel.is_set():
                raise JobCancelled()
            if provider == "remote.gpu":
                with server.gpu_admission.background(owner=owner):
                    if on_start is not None:
                        on_start()
                    current = _system.capture_gpu_sample(server.workspace)
                    if current.get("available") and (current.get("memory_free_mb") or 0) < minimum_free:
                        raise _config.AtomError(f"GPU memory is busy: HyperFrames needs {minimum_free} MB free to preserve capacity for image generation; {current.get('memory_free_mb')} MB is free", 429, "gpu_busy")
                    if current.get("available"):
                        samples.append(current)
                    sampler.start()
                    result = server.hyperframes.render(value, provider)
            else:
                if on_start is not None:
                    on_start()
                result = server.hyperframes.render(value, provider)
    except HyperFramesServiceError as error:
        raise _config.AtomError(str(error), error.status, error.code) from error
    finally:
        finished.set()
        if sampler.is_alive():
            sampler.join(timeout=2)
    result["execution"]["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    if provider == "remote.gpu":
        result["execution"]["gpu_metrics"] = _system.summarize_gpu_samples(samples)
    _config.log_event("HyperFrames remote render completed", provider=provider, elapsed_ms=result["execution"]["elapsed_ms"], duration_seconds=result["video"].get("duration_seconds"), job=owner or "-")
    return result


class AtomHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, address: tuple[str, int], workspace: Path):
        self.workspace = workspace; self.config = _config.load_config(workspace); self.credentials = _config.load_credentials(workspace)
        self.pairing_lock = threading.Lock(); self.inference_lock = threading.Lock(); self.graphics_lock = threading.Lock(); self.image_lock = threading.Lock(); self.audio_lock = threading.Lock(); self.gpu_admission = GpuAdmissionGate(); self.graphics_status_lock = threading.Lock(); self.media_render_lock = threading.Lock(); self.image_runtime_lock = threading.Lock()
        self.graphics_status_cache: dict[str, Any] | None = None; self.graphics_status_checked_at = 0.0
        self.deployments = _deployment.DeploymentManager(workspace, self.config)
        self.hyperframes = HyperFramesServiceManager(workspace, self.config)
        self.voice_runtime = VoiceRuntimeManager(workspace)
        self.media_artifacts = MediaArtifactStore(workspace / "media-artifacts")
        self.jobs = JobTable(workspace / "jobs")
        self._watchdog_stop = threading.Event()
        threading.Thread(target=self._watch, name="atom-watchdog", daemon=True).start()
        super().__init__(address, AtomHandler)

    def _watch(self) -> None:
        """Free the GPU of an operation that never ends, fail the jobs that ran too long or went silent, and forget the old ones."""
        while not self._watchdog_stop.wait(_config.WATCHDOG_SECONDS):
            try:
                for lease in self.gpu_admission.sweep_expired():
                    _config.log_event("gpu lease expired", kind=lease.kind, owner=lease.owner or "-")
                    job = self.jobs.get(lease.owner) if lease.owner else None
                    if job is not None:
                        job.cancel.set()
                for reason, identifiers in self.jobs.sweep().items():
                    for identifier in identifiers:
                        _config.log_event(f"job {reason}", job=identifier)
            except Exception as error:  # noqa: BLE001 - the watchdog must not die
                _config.log_event("watchdog error", reason=type(error).__name__)

    def server_close(self) -> None:
        self._watchdog_stop.set()
        try:
            # Wait for the active render to finish its transfer and cleanup
            # before stopping Producer and clearing its temporary workspace.
            with self.media_render_lock:
                self.hyperframes.shutdown()
        finally:
            super().server_close()

    def graphics_status(self) -> dict[str, Any]:
        with self.graphics_status_lock:
            if self.graphics_status_cache is not None and time.monotonic() - self.graphics_status_checked_at < 60:
                return dict(self.graphics_status_cache)
            try:
                from .graphics import probe_gpu
                result = probe_gpu()
            except ImportError as error:
                result = {"status": "not-installed", "gpu_accelerated": False, "reason": str(error)}
            self.graphics_status_cache = result
            self.graphics_status_checked_at = time.monotonic()
            return dict(result)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


class JobShim:
    """What the methods of a handler need when a job calls them: the server, and the job that asks."""

    def __init__(self, server: AtomHTTPServer, job: Job) -> None:
        self.server, self.job = server, job


def _sniff_media_type(data: bytes) -> str:
    return "image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg" if data.startswith(b"\xff\xd8\xff") else "application/octet-stream"


def run_image_job(server: AtomHTTPServer, value: dict, job: Job, workspace: Path) -> JobResult:
    started = time.monotonic()
    shim = JobShim(server, job)
    with server.gpu_admission.image(owner=job.id, seconds=job.deadline_seconds + 60), server.image_lock:
        job.check_cancelled()
        job.running()
        _config.log_event("image generation admitted", queued_images=server.gpu_admission.status()["queued_images"], job=job.id, request=job.request_id)
        result = shim._generate_image(value)
    data = base64.b64decode(result["data"][0]["b64_json"])
    path = workspace / "result.bin"
    path.write_bytes(data)
    record = {key: result[key] for key in ("profile", "seed", "resolved_seed") if key in result}
    record["execution"] = {"elapsed_ms": round((time.monotonic() - started) * 1000), "gpu": result.get("gpu_metrics", {}), "resource_policy": result.get("resource_policy", {})}
    return JobResult(path, _sniff_media_type(data), record)


def run_render_job(server: AtomHTTPServer, value: dict, job: Job, workspace: Path) -> JobResult:
    finished = threading.Event()

    def alive() -> None:
        while not finished.wait(20):
            job.report(None, "rendering", seconds=round(time.time() - (job.started_at or time.time())))

    threading.Thread(target=alive, name=f"atom-{job.id}-alive", daemon=True).start()
    try:
        result = run_hyperframes_render(server, value, owner=job.id, cancel=job.cancel, on_start=job.running)
    finally:
        finished.set()
    artifact = result.pop("artifact")
    data = base64.b64decode(artifact.pop("data_b64"))
    path = workspace / "result.bin"
    path.write_bytes(data)
    return JobResult(path, "video/mp4", {key: result[key] for key in ("video", "manifest", "execution") if key in result} | {"artifact": artifact})


class AtomHandler(BaseHTTPRequestHandler):
    server: AtomHTTPServer
    protocol_version = "HTTP/1.1"
    # A socket that sends or receives nothing for this long is dropped, so a client that stops reading does not hold a thread for ever.
    timeout = _config.RESPONSE_SOCKET_TIMEOUT_SECONDS
    request_id = "-"
    def log_message(self, format: str, *args: Any) -> None: return
    def _begin(self) -> None:
        """Give the request an id: the one that the client sent, or a new one. It is in the answer and in the log lines of the request."""
        sent = (self.headers.get("X-Request-Id") or "").strip()
        self.request_id = sent[:64] if sent and all(character.isalnum() or character in "-_." for character in sent) else uuid.uuid4().hex[:16]
    def _json(self, status: int, value: dict, no_store: bool = False) -> None:
        body = json.dumps(value).encode("utf-8"); self.send_response(status); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.send_header("X-Request-Id", self.request_id)
        if no_store: self.send_header("Cache-Control", "no-store")
        self.end_headers()
        started = time.monotonic()
        try:
            self.wfile.write(body); self.wfile.flush()
        except (OSError, TimeoutError) as error:
            # The work is done and the answer cannot be delivered: say so in the log, because the client only sees a silence.
            _config.log_event("response not delivered", path=self.path, status=status, bytes=len(body), seconds=round(time.monotonic() - started, 1), reason=type(error).__name__)
            self.close_connection = True
            return
        elapsed = time.monotonic() - started
        if len(body) > 1024 * 1024 or elapsed > 5:
            _config.log_event("response delivered", path=self.path, status=status, bytes=len(body), seconds=round(elapsed, 1))
    def _error(self, error: _config.AtomError) -> None: self._json(error.status, {"error": {"code": error.code, "message": str(error)}})
    def _media_artifact_error(self, error: MediaArtifactError) -> None: self._error(_config.AtomError(str(error), error.status, error.code))
    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", ""); prefix = "Bearer "
        return header.startswith(prefix) and _config.token_is_valid(_config.load_credentials(self.server.workspace), header[len(prefix):])
    def _body(self, maximum: int = _config.MAX_BODY) -> dict:
        raw_length = self.headers.get("Content-Length")
        try: length = int(raw_length or "-1")
        except ValueError: raise _config.AtomError("Content-Length is invalid", 400) from None
        if length < 0: raise _config.AtomError("Content-Length is required", 411)
        if length > maximum: raise _config.AtomError("Request body exceeds limit", 413, "request_too_large")
        try: value = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError): raise _config.AtomError("Request body must be JSON", 400, "invalid_json") from None
        if not isinstance(value, dict): raise _config.AtomError("Request body must be a JSON object")
        return value
    def _guard(self) -> bool:
        if not self._authorized(): self._json(401, {"error": {"code": "unauthorized", "message": "Bearer token required"}}); return False
        return True
    def _media_upload(self) -> None:
        if self.headers.get_content_type() != "application/octet-stream":
            raise _config.AtomError("Media artifacts must use application/octet-stream", 415, "media_content_type_invalid")
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            raise _config.AtomError("Content-Length is invalid", 400, "invalid_content_length") from None
        if length < 0:
            raise _config.AtomError("Content-Length is required", 411, "content_length_required")
        if length > MAX_ARTIFACT_BYTES:
            raise _config.AtomError(f"Media artifact exceeds {MAX_ARTIFACT_BYTES // (1024 * 1024)} MiB", 413, "media_artifact_too_large")
        try:
            result = self.server.media_artifacts.store(self.rfile, length, self.headers.get("X-Artifact-SHA256"), self.headers.get("X-Artifact-Extension", ".bin"))
        except MediaArtifactError as error:
            self._media_artifact_error(error)
            return
        except OSError as error:
            raise _config.AtomError(f"Could not store media artifact: {error}", 500, "media_artifact_storage_failed") from error
        _config.log_event("media artifact uploaded", artifact=result["id"], bytes=result["bytes"], sha256=result["sha256"], request=self.request_id)
        self._json(201, result, no_store=True)
    def _media_download(self, artifact_id: str) -> None:
        try:
            path = self.server.media_artifacts.path(artifact_id)
        except MediaArtifactError as error:
            self._media_artifact_error(error)
            return
        digest = hashlib.sha256()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(path.stat().st_size))
        self.send_header("X-Artifact-SHA256", _file_sha256(path))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Request-Id", self.request_id)
        self.end_headers()
        started = time.monotonic()
        try:
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(CHUNK_BYTES), b""):
                    digest.update(chunk)
                    self.wfile.write(chunk)
            self.wfile.flush()
        except (OSError, TimeoutError) as error:
            _config.log_event("media artifact download failed", artifact=artifact_id, bytes=path.stat().st_size, seconds=round(time.monotonic() - started, 1), reason=type(error).__name__)
            self.close_connection = True
            return
        _config.log_event("media artifact downloaded", artifact=artifact_id, bytes=path.stat().st_size, seconds=round(time.monotonic() - started, 1), sha256=digest.hexdigest())
    def _media_delete(self, artifact_id: str) -> None:
        try:
            self.server.media_artifacts.delete(artifact_id)
        except MediaArtifactError as error:
            self._media_artifact_error(error)
            return
        self._json(200, {"id": artifact_id, "deleted": True}, no_store=True)
    def do_GET(self) -> None:
        self._begin()
        if not self._guard(): return
        try:
            if self.path.startswith("/media/artifacts/"):
                self._media_download(self.path.split("?", 1)[0].removeprefix("/media/artifacts/"))
            elif self.path == "/health": self._json(200, {"status": "ok", "id": self.server.config["id"], "package": _config.SERVER_PACKAGE, "version": _config.SERVER_VERSION, "api_version": _config.API_VERSION})
            elif self.path == "/logs": self._logs()
            elif self.path == "/system":
                system = _system.discover_system(self.server.config, self.server.workspace)
                system["gpu_admission"] = self.server.gpu_admission.status()
                state = _config.load_state(self.server.workspace)
                system["bootstrap"] = state.get("bootstrap", {"status": "not_started"})
                video = state.get("video_profile", {})
                system["video"] = {"id": video.get("id", self.server.config.get("video", {}).get("default_profile")), "ready": bool(video.get("ready"))}
                self._json(200, system)
            elif self.path == "/status":
                report = _status.node_status(self.server.workspace, self.server.config)
                report["services"] = {"hyperframes": self.server.hyperframes.status(), "voice": self.server.voice_runtime.status()}
                report["api_version"] = _config.API_VERSION
                report["activity"] = self._activity()
                report["power"] = _power.status()
                report["gpu"] = _system.gpu_telemetry()
                self._json(200, report)
            elif self.path.split("?", 1)[0] == "/jobs":
                query = self.path.partition("?")[2]
                limit = next((int(part[6:]) for part in query.split("&") if part.startswith("limit=") and part[6:].isdigit()), 50)
                self._json(200, {"jobs": [{**job.to_dict(), "result": {"execution": (job.result or {}).get("execution")} if job.result else None} for job in self.server.jobs.recent(limit)]})
            elif self.path == "/ready": self._ready()
            elif self.path == "/v2/health/live": self._json(200, {"live": True})
            elif self.path == "/v2/health/ready": self._ready(standard=True)
            elif self.path == "/image/status": self._json(200, _system.image_probe(self.server.config))
            elif self.path == "/graphics/status":
                self._json(200, self.server.graphics_status())
            elif self.path == "/video/status":
                state = _config.load_state(self.server.workspace)
                configured = self.server.config.get("video", {})
                t2v_id = str(configured.get("default_profile", ""))
                i2v_id = str(configured.get("image_to_video_profile", ""))
                if not configured.get("enabled", False):
                    self._json(200, {"enabled": False, "id": "", "ready": False, "tasks": {"text_to_video": "blocked", "image_to_video": "blocked"}})
                    return
                image_runtime = _system.image_probe(self.server.config)
                runtime_ready = bool(image_runtime["model_api"] and image_runtime["models"])
                catalog_paths = _system.image_model_catalog_paths(self.server.config) if runtime_ready else None
                t2v_ready = runtime_ready and _status.video_profile_is_ready(state, t2v_id, allow_legacy_default=True) and _system.video_profile_catalogued(self.server.config, t2v_id, catalog_paths)
                i2v_ready = runtime_ready and bool(i2v_id) and _status.video_profile_is_ready(state, i2v_id) and _system.video_profile_catalogued(self.server.config, i2v_id, catalog_paths)
                self._json(200, {"id": t2v_id, "ready": t2v_ready, "tasks": {
                    "text_to_video": "ready" if t2v_ready else "blocked",
                    "image_to_video": "ready" if i2v_ready else "blocked",
                }})
            elif self.path == "/models": self._models()
            elif self.path == "/capabilities": self._capabilities()
            elif self.path == "/skills": self._skills()
            elif self.path == "/v1/models": self._models_openai()
            elif self.path.startswith("/jobs/"): self._job_get(self.path.split("?", 1)[0][6:])
            else: raise _config.AtomError("Endpoint not found", 404, "not_found")
        except _config.AtomError as error: self._error(error)
    def _logs(self) -> None:
        names = ("bootstrap.log", "llama-server.log", "stable-diffusion.log", "atom.log", "hyperframes-install.log", "hyperframes-cpu.log", "hyperframes-gpu.log")
        logs = {}
        for name in names:
            path = self.server.workspace / "logs" / name
            if not path.is_file():
                logs[name] = []
                continue
            try:
                logs[name] = path.read_text(encoding="utf-8", errors="replace").splitlines()[-120:]
            except OSError as error:
                logs[name] = [f"Could not read log: {error}"]
        self._json(200, {"logs": logs})

    def _models(self) -> None:
        state = _config.load_state(self.server.workspace); external: list[Any] = []
        try:
            status, response = _system.runtime_request(self.server.config, "GET", "/v1/models")
            if status < 300: external = response.get("data", [])
        except _config.AtomError: pass
        catalog = self.server.config.get("deployments", {}).get("models", {})
        self._json(200, {"installed": [{"id": key, **value} for key, value in state.get("models", {}).items()], "available": external, "external": bool(external), "catalog": [{"id": key, "role": value.get("role", "text"), "version": value.get("version"), "installed": key in state.get("models", {}), "mmproj_model": value.get("mmproj_model")} for key, value in catalog.items() if isinstance(value, dict) and value.get("role") != "artifact"]})
    def _capabilities(self) -> None:
        self._json(200, {"provider": "atom", "api_compatibility": "OpenAI chat completions plus Atom inference and remote Skill endpoints", "endpoints": {"agent": "POST /v1/chat/completions", "decision": "POST /decide", "extraction": "POST /extract", "image": "POST /image", "video": "POST /video", "skills": "GET /skills", "skill_execution": "POST /skills/run", "media_artifacts": "POST, GET, DELETE /media/artifacts", "gpu_graphics_status": "GET /graphics/status"}, "models": {"agent": self.server.config.get("models", {}).get("agent", self.server.config.get("default_model")), "decision": self.server.config.get("models", {}).get("decision", []), "extraction": self.server.config.get("models", {}).get("extraction")}, "decision_protocol": "System One via llama.cpp /v1/systemone", "image_profile": self.server.config.get("image", {}).get("default_profile"), "video_profile": self.server.config.get("video", {}).get("default_profile"), "remote_skills": {"execution_host": "atom-server", "image_generation": "stable-diffusion.cpp/CUDA", "image_motion": "Chromium WebGL2/ANGLE-D3D11", "hyperframes_rendering": "HyperFrames Producer with remote.cpu and remote.gpu providers", "motion_planning": "Atom CPU", "music_generation": "Atom procedural synthesis plus FFmpeg", "voice_synthesis": "Kokoro-82M on Windows CPU", "speech_transcription": "faster-whisper-small on Windows CPU"}})
    def _skills(self) -> None:
        probe = _system.image_probe(self.server.config)
        image_ready = bool(probe.get("model_api") and probe.get("models"))
        try:
            from .motion import SKILLS as motion_skills
        except ImportError:
            motion_skills = ()
        graphics = self.server.graphics_status()
        graphics_status = "ready" if graphics.get("gpu_accelerated") else "unverified" if graphics.get("status") == "unverified" else "blocked"
        audio_ready = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
        audio_reason = None if audio_ready else "FFmpeg and FFprobe are required"
        voice = self.server.voice_runtime.status()
        voice_status = "ready" if voice["ready"] else "blocked"
        skills = [{"id": "image.generate", "status": "ready" if image_ready else "blocked", "location": "windows-gpu", "backend": "stable-diffusion.cpp/cuda"}, {"id": "motion.image", "status": graphics_status, "location": "windows-gpu", "backend": graphics.get("backend"), "device": graphics.get("renderer"), "reason": graphics.get("reason")}, {"id": "music.generate", "status": "ready" if audio_ready else "blocked", "location": "windows-cpu", "backend": "atom-procedural-ffmpeg", "reason": audio_reason}, {"id": "audio.mix", "status": "ready" if audio_ready else "blocked", "location": "windows-cpu", "backend": "ffmpeg", "reason": audio_reason}, {"id": "voice.synthesis", "status": voice_status, "location": "windows-cpu", "backend": "kokoro-82m", "models": voice.get("models", {}), "reason": voice.get("detail")}, {"id": "speech.transcription", "status": voice_status, "location": "windows-cpu", "backend": "faster-whisper-small", "models": voice.get("models", {}), "reason": voice.get("detail")}]
        skills.extend({"id": name, "status": "ready", "location": "windows-cpu", "backend": "atom-motion-plan"} for name in motion_skills)
        rendering = self.server.hyperframes.status()
        cpu_provider = rendering["providers"].get("remote.cpu", {})
        gpu_provider = rendering["providers"].get("remote.gpu", {})
        skills.append({"id": "hyperframes.render", "status": "ready" if "ready" in {cpu_provider.get("status"), gpu_provider.get("status")} else "blocked", "location": "atom-server", "engine": "HyperFrames Producer", "providers": rendering["providers"]})
        self._json(200, {"schema": "atom.skill-catalog/v1", "server_version": _config.SERVER_VERSION, "skills": skills, "rendering": rendering})

    def _skill_run(self, body: dict) -> None:
        skill, value = body.get("skill"), body.get("input", {})
        if not isinstance(skill, str) or not isinstance(value, dict):
            raise _config.AtomError("skill and object input are required")
        if skill == "hyperframes.render":
            result = run_hyperframes_render(self.server, value)
            self._json(200, result)
            return
        if skill in {"image.generate", "prompt-to-image"}:
            started = time.monotonic()
            with self.server.gpu_admission.image(), self.server.image_lock:
                _config.log_event("image generation admitted", queued_images=self.server.gpu_admission.status()["queued_images"])
                result = self._generate_image(value)
            result["skill"] = "image.generate"
            result["execution"] = {"host": "atom-server", "platform": "windows", "location": "windows-gpu", "backend": "stable-diffusion.cpp/cuda", "elapsed_ms": round((time.monotonic() - started) * 1000), "gpu": result.pop("gpu_metrics", {}), "resource_policy": result.pop("resource_policy", {})}
            self._json(200, result)
            return
        if skill == "music.generate":
            from .music import MusicError, generate
            seconds, seed = value.get("seconds"), value.get("seed", 7)
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or isinstance(seed, bool) or not isinstance(seed, int):
                raise _config.AtomError("input.seconds must be a number and input.seed must be an integer", 400, "skill_input_invalid")
            started = time.monotonic()
            try:
                with self.server.audio_lock:
                    audio, report = generate(float(seconds), seed)
            except MusicError as error:
                raise _config.AtomError(str(error), error.status, error.code) from error
            try:
                with tempfile.TemporaryDirectory(prefix="atom-music-") as temporary:
                    output_path = Path(temporary) / "soundtrack.wav"
                    output_path.write_bytes(audio)
                    with output_path.open("rb") as soundtrack:
                        artifact = self.server.media_artifacts.store(soundtrack, len(audio), hashlib.sha256(audio).hexdigest(), ".wav")
            except (MediaArtifactError, OSError) as error:
                status = error.status if isinstance(error, MediaArtifactError) else 500
                code = error.code if isinstance(error, MediaArtifactError) else "media_artifact_storage_failed"
                raise _config.AtomError(f"Could not store the generated soundtrack: {error}", status, code) from error
            result = {"status": "completed", "skill": skill, "output": {"artifact": artifact}, "execution": {"host": "atom-server", "platform": "windows", "location": "windows-cpu", "backend": "atom-procedural-ffmpeg", "elapsed_ms": round((time.monotonic() - started) * 1000)}, "metadata": report}
            self._json(200, result, no_store=True)
            return
        if skill == "audio.mix":
            if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
                raise _config.AtomError("audio.mix requires FFmpeg and FFprobe on Atom Server", 503, "audio_runtime_unavailable")
            input_ids = {name: value.get(name) for name in ("video_artifact", "voice_artifact", "music_artifact")}
            if any(not isinstance(item, str) for item in input_ids.values()):
                raise _config.AtomError("audio.mix requires video_artifact, voice_artifact, and music_artifact ids", 400, "skill_input_invalid")
            started = time.monotonic()
            try:
                video, voice, music = (self.server.media_artifacts.path(str(input_ids[name])) for name in ("video_artifact", "voice_artifact", "music_artifact"))
                with tempfile.TemporaryDirectory(prefix="atom-audio-mix-") as temporary:
                    output_path = Path(temporary) / "video.mp4"
                    with self.server.audio_lock:
                        report = _audio.mix_audio(video, voice, output_path, music=music, duration_policy="fit")
                    report.pop("path", None)
                    for source_name in ("voice", "music"):
                        if isinstance(report.get("audio", {}).get(source_name), dict):
                            report["audio"][source_name].pop("path", None)
                    with output_path.open("rb") as audio_file:
                        artifact = self.server.media_artifacts.store(audio_file, output_path.stat().st_size, report.get("sha256"), ".mp4")
            except MediaArtifactError as error:
                raise _config.AtomError(str(error), error.status, error.code) from error
            except _audio.MediaAudioError as error:
                raise _config.AtomError(str(error), 400, "audio_mix_failed") from error
            except OSError as error:
                raise _config.AtomError(f"Could not store the mixed MP4: {error}", 500, "media_artifact_storage_failed") from error
            result = {"status": "completed", "skill": skill, "output": {"artifact": artifact}, "execution": {"host": "atom-server", "platform": "windows", "location": "windows-cpu", "backend": "ffmpeg", "elapsed_ms": round((time.monotonic() - started) * 1000)}, "metadata": report}
            self._json(200, result, no_store=True)
            return
        if skill == "voice.synthesis":
            text, language, pace, target = value.get("text"), value.get("language"), value.get("pace_wpm", 145), value.get("target_seconds")
            if not isinstance(text, str) or not text.strip() or len(text) > 20000:
                raise _config.AtomError("voice.synthesis input.text must contain 1 to 20000 characters", 400, "skill_input_invalid")
            if language not in ("en", "es") or isinstance(pace, bool) or not isinstance(pace, int) or not 80 <= pace <= 300 or isinstance(target, bool) or not isinstance(target, (int, float)) or not math.isfinite(float(target)) or not 0 < float(target) <= 600:
                raise _config.AtomError("voice.synthesis requires language en/es, pace_wpm 80-300, and target_seconds 0-600", 400, "skill_input_invalid")
            if not self.server.voice_runtime.status()["ready"]:
                raise _config.AtomError("Kokoro and faster-whisper are not ready on Atom Server. Run atom start to prepare voice models.", 503, "voice_runtime_unavailable")
            started = time.monotonic()
            try:
                with tempfile.TemporaryDirectory(prefix="atom-voice-") as temporary, self.server.audio_lock:
                    output_path = Path(temporary) / "voice.wav"
                    report = self.server.voice_runtime.run("narrate", {"text": text, "output": str(output_path), "language": language, "pace": pace, "target_seconds": float(target)}, timeout=7200)
                    if not output_path.is_file() or output_path.stat().st_size < 44:
                        raise VoiceRuntimeError("Kokoro returned an empty narration WAV")
                    with output_path.open("rb") as output_audio:
                        header = output_audio.read(12)
                    if not header.startswith(b"RIFF") or header[8:12] != b"WAVE":
                        raise VoiceRuntimeError("Kokoro returned an invalid narration WAV")
                    with output_path.open("rb") as output_audio:
                        artifact = self.server.media_artifacts.store(output_audio, output_path.stat().st_size, None, ".wav")
            except VoiceRuntimeError as error:
                raise _config.AtomError(str(error), 502, "voice_inference_failed") from error
            except (MediaArtifactError, OSError) as error:
                status = error.status if isinstance(error, MediaArtifactError) else 500
                code = error.code if isinstance(error, MediaArtifactError) else "media_artifact_storage_failed"
                raise _config.AtomError(f"Could not store the voice artifact: {error}", status, code) from error
            self._json(200, {"status": "completed", "skill": skill, "output": {"artifact": artifact}, "execution": {"host": "atom-server", "platform": "windows", "location": "windows-cpu", "backend": "kokoro-82m+faster-whisper-small", "elapsed_ms": round((time.monotonic() - started) * 1000)}, "metadata": report}, no_store=True)
            return
        if skill == "speech.transcription":
            video_id, script, language = value.get("video_artifact"), value.get("script"), value.get("language")
            if not isinstance(video_id, str) or not isinstance(script, str) or not script.strip() or len(script) > 20000 or language not in ("en", "es"):
                raise _config.AtomError("speech.transcription requires video_artifact id, script text, and language en/es", 400, "skill_input_invalid")
            if not self.server.voice_runtime.status()["ready"]:
                raise _config.AtomError("faster-whisper is not ready on Atom Server. Run atom start to prepare voice models.", 503, "voice_runtime_unavailable")
            started = time.monotonic()
            try:
                video_path = self.server.media_artifacts.path(video_id)
                with tempfile.TemporaryDirectory(prefix="atom-transcription-") as temporary, self.server.audio_lock:
                    root = Path(temporary)
                    audio_path = root / "speech.wav"
                    _audio._run([shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", str(audio_path)])
                    duration = _audio._duration(_audio._probe(video_path))
                    report = self.server.voice_runtime.run("transcribe", {"input": str(audio_path), "language": language}, timeout=7200)
                    subtitles, alignment = transcript_srt(script, report.get("segments", []), duration)
                    if not subtitles:
                        raise VoiceRuntimeError("The narration could not be matched to the speech in the video")
            except MediaArtifactError as error:
                raise _config.AtomError(str(error), error.status, error.code) from error
            except (VoiceRuntimeError, _audio.MediaAudioError) as error:
                raise _config.AtomError(str(error), 502, "speech_transcription_failed") from error
            self._json(200, {"status": "completed", "skill": skill, "output": {"subtitles_srt": subtitles}, "execution": {"host": "atom-server", "platform": "windows", "location": "windows-cpu", "backend": "faster-whisper-small", "elapsed_ms": round((time.monotonic() - started) * 1000)}, "metadata": {"language": report.get("language", language), "segments": len(report.get("segments", [])), "alignment": alignment, "video_duration_seconds": duration}}, no_store=True)
            return
        if skill in {"motion.image", "graphics.webgl-motion"}:
            try:
                from .graphics import GraphicsError, render_image_motion
            except ImportError as error:
                raise _config.AtomError("GPU motion runtime is not installed. Update Atom Server on Windows.", 503, "graphics_runtime_unavailable") from error
            started = time.monotonic()
            samples: list[dict[str, Any]] = []
            finished = threading.Event()

            def sample_gpu() -> None:
                while not finished.is_set():
                    sample = _system.capture_gpu_sample(self.server.workspace)
                    if sample.get("available"):
                        samples.append(sample)
                    finished.wait(_config.GPU_SAMPLE_INTERVAL_SECONDS)

            sampler = threading.Thread(target=sample_gpu, daemon=True)
            try:
                with self.server.gpu_admission.background(), self.server.graphics_lock:
                    initial_sample = _system.capture_gpu_sample(self.server.workspace)
                    minimum_free = max(
                        int(self.server.config.get("gpu", {}).get("minimum_free_memory_mb", 1024)),
                        int(self.server.config.get("gpu", {}).get("image_reserve_memory_mb", 2304)),
                    )
                    if initial_sample.get("available") and (initial_sample.get("memory_free_mb") or 0) < minimum_free:
                        raise _config.AtomError(f"GPU memory is busy: motion rendering needs {minimum_free} MB free to preserve capacity for image generation; {initial_sample.get('memory_free_mb')} MB is free", 429, "gpu_busy")
                    if initial_sample.get("available"):
                        samples.append(initial_sample)
                    sampler.start()
                    result = render_image_motion(value)
            except _config.AtomError:
                raise
            except GraphicsError as error:
                raise _config.AtomError(str(error), 400, "graphics_input_invalid") from error
            finally:
                finished.set()
                if sampler.is_alive():
                    sampler.join(timeout=2)
            result["execution"]["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            result["execution"]["gpu_metrics"] = _system.summarize_gpu_samples(samples)
            _config.log_event("remote GPU motion Skill completed", skill="motion.image", backend=result["execution"].get("backend"), renderer=result["execution"].get("gpu_renderer"), elapsed_ms=result["execution"].get("elapsed_ms"), gpu_peak_utilization=result["execution"]["gpu_metrics"].get("peak_utilization_gpu_percent"))
            self._json(200, result)
            return
        if skill.startswith("motion."):
            try:
                from .motion import SKILLS as motion_skills
                from .motion import apply_skill as apply_motion_skill
            except ImportError as error:
                raise _config.AtomError("Server motion Skills are not installed. Update Atom Server.", 503, "motion_runtime_unavailable") from error
            if skill not in motion_skills:
                raise _config.AtomError(f"Unknown motion Skill: {skill}", 404, "skill_not_found")
            project, config = value.get("project"), value.get("config", {})
            scene_id, cues = value.get("scene_id"), value.get("caption_cues")
            if not isinstance(project, dict) or not isinstance(config, dict):
                raise _config.AtomError("input.project and input.config must be objects")
            if cues is not None and not isinstance(cues, dict):
                raise _config.AtomError("input.caption_cues must be an object")
            started = time.monotonic()
            try:
                with tempfile.TemporaryDirectory(prefix="atom-motion-") as temporary:
                    root = Path(temporary)
                    (root / "scene.json").write_text(json.dumps(project, ensure_ascii=False), encoding="utf-8")
                    config_path = root / "skill-config.json"
                    config_path.write_text(json.dumps({"schema": "atom.motion-skill-config/v1", "skill": skill, "config": config}, ensure_ascii=False), encoding="utf-8")
                    if cues is not None:
                        (root / "caption-cues.json").write_text(json.dumps(cues, ensure_ascii=False), encoding="utf-8")
                    result = apply_motion_skill(root, skill, config_path=config_path, scene_id=scene_id)
                    output_project = json.loads((root / "scene.json").read_text(encoding="utf-8"))
                    motion_plan = json.loads((root / "motion-plan.json").read_text(encoding="utf-8"))
            except (ValueError, OSError, json.JSONDecodeError) as error:
                raise _config.AtomError(f"Motion Skill failed validation: {error}", 400, "skill_input_invalid") from error
            self._json(200, {"status": "completed", "skill": skill, "output": {"project": output_project, "motion_plan": motion_plan}, "execution": {"host": "atom-server", "platform": "windows", "location": "windows-cpu", "backend": "atom-motion-plan", "elapsed_ms": round((time.monotonic() - started) * 1000)}, "metadata": {"schema": result.get("schema")}})
            return
        raise _config.AtomError(f"Skill is not registered on Atom Server: {skill}", 404, "skill_not_found")

    def _models_openai(self) -> None:
        models = self.server.config.get("deployments", {}).get("models", {})
        self._json(200, {"object": "list", "data": [{"id": key, "object": "model", "owned_by": "atom", "role": value.get("role", "text")} for key, value in models.items() if isinstance(value, dict) and value.get("role") != "artifact"]})
    def do_POST(self) -> None:
        self._begin()
        try:
            if self.path.split("?", 1)[0] == "/media/artifacts":
                self.close_connection = True
                if self._guard():
                    self._media_upload()
                return
            body = self._body(_config.MAX_SKILL_BODY if self.path == "/skills/run" else _config.MAX_BODY)
            if self.path == "/pair":
                self._pair(body)
            elif not self._guard():
                return
            elif self.path == "/deploy":
                job = self.server.deployments.start(body.get("type"), body.get("target")); self._json(202, {"job_id": job["id"], "status": job["status"]})
            elif self.path == "/runtime": self._runtime(body)
            elif self.path == "/run": self._run(body)
            elif self.path == "/v1/chat/completions": self._openai_chat(body)
            elif self.path == "/decide": self._decide(body)
            elif self.path == "/extract": self._extract(body)
            elif self.path == "/image": self._image(body)
            elif self.path == "/v1/images/generations": self._openai_image(body)
            elif self.path == "/skills/run": self._skill_run(body)
            elif self.path == "/jobs": self._job_submit(body)
            elif self.path == "/video":
                with self.server.gpu_admission.background():
                    self._video(body)
            else: raise _config.AtomError("Endpoint not found", 404, "not_found")
        except _config.AtomError as error: self._error(error)
    def do_DELETE(self) -> None:
        self._begin()
        if not self._guard(): return
        try:
            if self.path.startswith("/media/artifacts/"):
                self._media_delete(self.path.split("?", 1)[0].removeprefix("/media/artifacts/"))
                return
            if not self.path.startswith("/jobs/"): raise _config.AtomError("Endpoint not found", 404, "not_found")
            try: job = self.server.jobs.cancel(self.path.split("?", 1)[0][6:])
            except JobError as error: raise _config.AtomError(str(error), error.status, error.code) from error
            _config.log_event("job cancel requested", job=job.id, state=job.state, request=self.request_id)
            self._json(200, job.to_dict())
        except _config.AtomError as error: self._error(error)
    def _ready(self, standard: bool = False) -> None:
        """Ready means that it can do the work: the setup is done and at least one capability is ready. `/health` only says that the process answers.

        `/v2/health/ready` is the same answer in the shape of the Open Inference Protocol: 200 when ready and 503 when not.
        """
        bootstrap = _config.load_state(self.server.workspace).get("bootstrap", {"status": "not_started"})
        capabilities = _status.node_status(self.server.workspace, self.server.config).get("capabilities", {})
        usable = sorted(name for name, state in capabilities.items() if state == "ready")
        idle = sorted(name for name, state in capabilities.items() if state == "idle")
        ready = bootstrap.get("status") in ("ready", "complete", "completed") and bool(usable or idle)
        if standard:
            self._json(200 if ready else 503, {"ready": ready})
            return
        self._json(200, {"ready": ready, "bootstrap": bootstrap, "capabilities_ready": usable, "capabilities_idle": idle})

    def _activity(self) -> dict:
        """What the server is doing now and who waits, which a client reads to say why it waits."""
        gate = self.server.gpu_admission.status()
        return {
            "jobs": [{"id": job.id, "kind": job.kind, "state": job.state, "started_at": job.started_at, "progress": job.progress, "eta_seconds": job.eta_seconds()} for job in self.server.jobs.active()],
            "gpu": gate,
        }
    def _job_submit(self, body: dict) -> None:
        kind, value, key = body.get("kind"), body.get("input"), body.get("idempotency_key")
        if kind not in ("image", "render"): raise _config.AtomError("kind must be image or render", 400, "job_kind_invalid")
        if not isinstance(value, dict): raise _config.AtomError("input must be an object", 400, "job_input_invalid")
        if key is not None and (not isinstance(key, str) or not 1 <= len(key) <= 128): raise _config.AtomError("idempotency_key must be 1 to 128 characters", 400, "job_key_invalid")
        server, request_id = self.server, self.request_id
        if kind == "image":
            deadline = _config.IMAGE_JOB_SECONDS
            def runner(job: Job, workspace: Path) -> JobResult: return run_image_job(server, value, job, workspace)
        else:
            milliseconds = value.get("max_render_ms", 15 * 60 * 1000)
            deadline = (milliseconds / 1000.0 + 120.0) if isinstance(milliseconds, int) and not isinstance(milliseconds, bool) and milliseconds > 0 else 1020.0
            def runner(job: Job, workspace: Path) -> JobResult: return run_render_job(server, value, job, workspace)
        job, created = server.jobs.submit(kind, runner, request_id=request_id, key=key, deadline_seconds=deadline)
        _config.log_event("job accepted" if created else "job already exists", job=job.id, kind=kind, request=request_id)
        self._json(202 if created else 200, {**job.to_dict(), "created": created})
    def _job_get(self, rest: str) -> None:
        identifier, _, part = rest.partition("/")
        job = self.server.jobs.get(identifier)
        if job is None:
            legacy = _config.load_state(self.server.workspace).get("jobs", {}).get(identifier)  # a deployment started by `/deploy`
            if not legacy or part: raise _config.AtomError("Job not found", 404, "job_not_found")
            self._json(200, legacy); return
        if part == "":
            self._json(200, job.to_dict()); return
        if part != "result": raise _config.AtomError("Endpoint not found", 404, "not_found")
        try: _job, path = self.server.jobs.result_file(identifier)
        except JobError as error: raise _config.AtomError(str(error), error.status, error.code) from error
        size = path.stat().st_size
        try: span = parse_range(self.headers.get("Range"), size)
        except JobError as error: raise _config.AtomError(str(error), error.status, error.code) from error
        start, end = span if span else (0, size - 1)
        self.send_response(206 if span else 200)
        self.send_header("Content-Type", job.result["media_type"]); self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes"); self.send_header("ETag", '"' + job.result["sha256"] + '"'); self.send_header("X-Content-SHA256", job.result["sha256"]); self.send_header("X-Request-Id", self.request_id)
        if span: self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        began = time.monotonic(); sent = 0
        try:
            with path.open("rb") as handle:
                handle.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    block = handle.read(min(1024 * 1024, remaining))
                    if not block: break
                    self.wfile.write(block); sent += len(block); remaining -= len(block)
            self.wfile.flush()
        except (OSError, TimeoutError) as error:
            _config.log_event("response not delivered", path=self.path, status=206 if span else 200, bytes=sent, of=end - start + 1, seconds=round(time.monotonic() - began, 1), reason=type(error).__name__, request=self.request_id)
            self.close_connection = True
            return
        _config.log_event("result delivered", job=job.id, bytes=sent, seconds=round(time.monotonic() - began, 1), request=self.request_id)
    def _pair(self, body: dict) -> None:
        code, name = body.get("code"), body.get("name")
        if not isinstance(code, str) or not isinstance(name, str):
            raise _config.AtomError("code and name are required")
        with self.server.pairing_lock:
            token, client = _config.consume_pairing(self.server.workspace, code, name, self.client_address[0])
        _config.log_event("client paired", client=client["name"], address=self.client_address[0])
        self._json(201, {"token": token, "client": client}, no_store=True)
    def _runtime(self, body: dict) -> None:
        action = body.get("action")
        if action == "start": self._json(200, {"status": "running", "runtime": _deployment.start_managed_runtime(self.server.workspace, self.server.config, body.get("model"))})
        elif action == "stop": self._json(200, {"status": "stopped", "stopped": _deployment.stop_managed_runtime(self.server.workspace)})
        else: raise _config.AtomError("action must be start or stop")
    def _run(self, body: dict) -> None:
        model, input_value = body.get("model", self.server.config.get("models", {}).get("code", self.server.config["default_model"])), body.get("input")
        if not isinstance(model, str) or not isinstance(input_value, dict) or not isinstance(input_value.get("prompt"), str): raise _config.AtomError("input.prompt is required")
        if model in self.server.config.get("deployments", {}).get("models", {}):
            with self.server.gpu_admission.background(), self.server.inference_lock:
                self._load_registered_model(model)
                self._run_loaded(model, input_value)
            return
        with self.server.gpu_admission.background():
            if not _system.runtime_connected(self.server.config): raise _config.AtomError("llama-server is unavailable", 503, "runtime_unavailable")
            installed = _config.load_state(self.server.workspace).get("models", {})
            status, models = _system.runtime_request(self.server.config, "GET", "/v1/models")
            external_ids = {item.get("id") for item in models.get("data", []) if isinstance(item, dict)} if status < 400 else set()
            if model not in installed and model not in external_ids:
                raise _config.AtomError("Model is not installed or available from llama-server", 404, "model_not_found")
            payload = {"model": model, "messages": [{"role": "user", "content": input_value["prompt"]}], "stream": False}
            if isinstance(input_value.get("max_tokens"), int) and 1 <= input_value["max_tokens"] <= 8192: payload["max_tokens"] = input_value["max_tokens"]
            _config.log_event("llama-server inference requested", model=model)
            status, response = _system.runtime_request(self.server.config, "POST", "/v1/chat/completions", payload)
            if status >= 400: self._json(status, response); return
            try: text = response["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError): raise _config.AtomError("Runtime returned an invalid completion", 502, "runtime_response_invalid") from None
            _config.log_event("llama-server inference completed", model=model)
            self._json(200, {"model": model, "output": {"text": text}, "status": "completed", "metadata": {"runtime": response}})
    def _openai_chat(self, body: dict) -> None:
        model = body.get("model", self.server.config.get("models", {}).get("code", self.server.config["default_model"]))
        messages = body.get("messages")
        if not isinstance(model, str) or not isinstance(messages, list) or not messages:
            raise _config.AtomError("model and nonempty messages are required")
        for message in messages:
            if not isinstance(message, dict) or not isinstance(message.get("content"), str):
                raise _config.AtomError("messages must contain text content")
        if not any(message["content"].strip() for message in messages):
            raise _config.AtomError("messages must contain nonempty text content")
        with self.server.gpu_admission.background(), self.server.inference_lock:
            self._load_registered_model(model)
            inference = {"messages": messages, "max_tokens": body.get("max_tokens", 1024)}
            if isinstance(body.get("chat_template_kwargs"), dict):
                inference["chat_template_kwargs"] = body["chat_template_kwargs"]
            if isinstance(body.get("reasoning_effort"), str):
                inference["reasoning_effort"] = body["reasoning_effort"]
            text, usage = self._infer_loaded(model, inference)
        response = {"id": "chatcmpl-" + uuid.uuid4().hex[:16], "object": "chat.completion", "created": int(time.time()), "model": model, "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}
        if usage is not None:
            response["usage"] = usage
        self._json(200, response)
    def _load_registered_model(self, model: str) -> None:
        config = self.server.config
        definition = config.get("deployments", {}).get("models", {}).get(model)
        if not isinstance(definition, dict) or definition.get("role") == "artifact":
            raise _config.AtomError(f"Model is not available for inference: {model}", 404, "model_not_found")
        manager = self.server.deployments
        names = [definition.get("mmproj_model"), model]
        for name in names:
            if not isinstance(name, str):
                continue
            installed = _config.load_state(self.server.workspace).get("models", {}).get(name, {})
            path = Path(str(installed.get("path", "")))
            registered = config.get("deployments", {}).get("models", {}).get(name, {})
            if not path.is_file() or not _system.verify_checksum(path, str(registered.get("sha256", ""))):
                job = manager.start("model", name)
                _deployment.wait_for_deployment(self.server.workspace, str(job["id"]))
        _deployment.start_managed_runtime(self.server.workspace, config, model)
    def _run_loaded(self, model: str, input_value: dict) -> None:
        text, usage = self._infer_loaded(model, input_value)
        response = {"model": model, "output": {"text": text}, "status": "completed"}
        if usage is not None:
            response["usage"] = usage
        self._json(200, response)
    def _infer_loaded(self, model: str, input_value: dict) -> tuple[str, dict | None]:
        prompt = input_value.get("prompt")
        messages = input_value.get("messages")
        if isinstance(messages, list):
            if not messages or any(not isinstance(message, dict) or not isinstance(message.get("content"), str) for message in messages):
                raise _config.AtomError("input.messages must contain text messages")
        elif isinstance(prompt, str) and prompt.strip():
            messages = [{"role": "user", "content": prompt}]
        else:
            raise _config.AtomError("input.prompt is required")
        payload = {"model": model, "messages": messages, "stream": False}
        if isinstance(input_value.get("max_tokens"), int) and 1 <= input_value["max_tokens"] <= 8192:
            payload["max_tokens"] = input_value["max_tokens"]
        if isinstance(input_value.get("temperature"), (int, float)):
            payload["temperature"] = max(0.0, min(2.0, float(input_value["temperature"])))
        if isinstance(input_value.get("chat_template_kwargs"), dict):
            payload["chat_template_kwargs"] = input_value["chat_template_kwargs"]
        if isinstance(input_value.get("reasoning_effort"), str):
            payload["reasoning_effort"] = input_value["reasoning_effort"]
        inference_started = time.monotonic()
        with GpuSampler(lambda: _system.capture_gpu_sample(self.server.workspace), _config.GPU_SAMPLE_INTERVAL_SECONDS) as gpu_sampler:
            status, response = _system.runtime_request(self.server.config, "POST", "/v1/chat/completions", payload)
        if status >= 400:
            raise _config.AtomError(f"Model inference failed: {response}", 502, "runtime_inference_failed")
        try:
            text = str(response["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError):
            raise _config.AtomError("Runtime returned an invalid completion", 502, "runtime_response_invalid") from None
        usage = dict(response["usage"]) if isinstance(response.get("usage"), dict) else None
        if usage is not None:
            usage.setdefault("source", "llama.cpp.usage")
        if usage is None and isinstance(response.get("timings"), dict):
            timings = response["timings"]
            prompt_tokens, output_tokens = timings.get("prompt_n"), timings.get("predicted_n")
            if isinstance(prompt_tokens, int) and isinstance(output_tokens, int):
                usage = {"prompt_tokens": prompt_tokens, "completion_tokens": output_tokens, "total_tokens": prompt_tokens + output_tokens, "source": "runtime.timings"}
        if usage is None:
            usage = {"source": "atom.server_timing"}
        if isinstance(response.get("timings"), dict):
            usage["runtime_timings"] = {
                key: value for key, value in response["timings"].items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            }
        usage["performance"] = {
            "server_elapsed_ms": round((time.monotonic() - inference_started) * 1000),
            "gpu": _system.summarize_gpu_samples(gpu_sampler.samples),
        }
        return text, usage
    def _decide(self, body: dict) -> None:
        model = body.get("model", self.server.config.get("models", {}).get("decision", ["d1-3b"])[0])
        if not isinstance(model, str) or model not in self.server.config.get("models", {}).get("decision", []):
            raise _config.AtomError("model must be one of the registered decision models", 400, "invalid_model")
        if "questions" not in body or not isinstance(body.get("questions"), dict) or not body["questions"]:
            raise _config.AtomError("questions must be a nonempty object with typed System One questions")
        payload = {key: value for key, value in body.items() if key in ("state", "questions", "images", "files")}
        if "state" not in payload:
            payload["state"] = None
        inference_started = time.monotonic()
        with self.server.gpu_admission.background(), self.server.inference_lock:
            self._load_registered_model(model)
            with GpuSampler(lambda: _system.capture_gpu_sample(self.server.workspace), _config.GPU_SAMPLE_INTERVAL_SECONDS) as gpu_sampler:
                status, response = _system.runtime_request(self.server.config, "POST", "/v1/systemone", payload)
        if status >= 400:
            self._json(status, response); return
        usage = response.get("usage") if isinstance(response, dict) else None
        if isinstance(usage, dict):
            usage = dict(usage)
            usage.setdefault("source", "llama.cpp.systemone")
        else:
            usage = {}
        usage["performance"] = {
            "server_elapsed_ms": round((time.monotonic() - inference_started) * 1000),
            "gpu": _system.summarize_gpu_samples(gpu_sampler.samples),
        }
        response["usage"] = usage
        self._json(200, {"model": model, "status": "completed", "decisions": response})
    def _extract(self, body: dict) -> None:
        document, template = body.get("document"), body.get("template")
        model = body.get("model", self.server.config.get("models", {}).get("extraction"))
        if not isinstance(document, str) or not document.strip() or len(document) > 100000:
            raise _config.AtomError("document must contain 1 to 100000 characters")
        if not isinstance(template, dict) or not template:
            raise _config.AtomError("template must be a nonempty JSON object describing the fields to extract")
        if model != self.server.config.get("models", {}).get("extraction"):
            raise _config.AtomError("model must be the configured NuExtract profile", 400, "invalid_model")
        prompt = "# Template:\n" + json.dumps(template, ensure_ascii=False, indent=2) + "\n" + document.strip()
        with self.server.gpu_admission.background(), self.server.inference_lock:
            self._load_registered_model(model)
            text, usage = self._infer_loaded(model, {"prompt": prompt, "max_tokens": 2048, "temperature": 0.0})
        try:
            extracted = json.loads(text)
        except json.JSONDecodeError:
            response = {"model": model, "status": "completed_with_parse_warning", "output": {"raw_text": text}}
            if usage is not None: response["usage"] = usage
            self._json(200, response); return
        response = {"model": model, "status": "completed", "output": {"data": extracted}}
        if usage is not None: response["usage"] = usage
        self._json(200, response)
    def _image(self, body: dict) -> None:
        started = time.monotonic()
        with self.server.gpu_admission.image(), self.server.image_lock:
            _config.log_event("image generation admitted", queued_images=self.server.gpu_admission.status()["queued_images"])
            response = self._generate_image(body)
        response["execution"] = {"host": "atom-server", "platform": "windows", "location": "windows-gpu", "backend": "stable-diffusion.cpp/cuda", "elapsed_ms": round((time.monotonic() - started) * 1000), "gpu": response.pop("gpu_metrics", {}), "resource_policy": response.pop("resource_policy", {})}
        self._json(200, response)

    def _openai_image(self, body: dict) -> None:
        """`POST /v1/images/generations`: the image API of OpenAI, so that its clients work. One image, as base64, at a size that Atom can make."""
        if body.get("n", 1) != 1:
            raise _config.AtomError("n must be 1: Atom makes one image per request")
        if body.get("response_format", "b64_json") != "b64_json":
            raise _config.AtomError("response_format must be b64_json: Atom does not host images at a URL")
        size = body.get("size", "1024x1024")
        try:
            width, height = (int(part) for part in str(size).split("x", 1))
        except ValueError as error:
            raise _config.AtomError("size must look like 1024x1024") from error
        asked = {"prompt": body.get("prompt"), "width": width, "height": height}
        for name in ("steps", "seed", "negative_prompt"):
            if name in body:
                asked[name] = body[name]
        started = time.monotonic()
        with self.server.gpu_admission.image(), self.server.image_lock:
            response = self._generate_image(asked)
        self._json(200, {"created": int(time.time()), "data": response["data"], "model": response.get("profile"), "elapsed_ms": round((time.monotonic() - started) * 1000)})

    def _generate_image(self, body: dict) -> dict:
        prompt = body.get("prompt")
        negative_prompt = body.get("negative_prompt", "static shot, still image, frozen frame, no motion, camera locked, blurry, low quality, text, watermark")
        width, height, steps = body.get("width", 1024), body.get("height", 1024), body.get("steps", 8)
        seed = body.get("seed", -1)
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 2000:
            raise _config.AtomError("prompt must contain 1 to 2000 characters")
        if not isinstance(negative_prompt, str) or len(negative_prompt) > 2000:
            raise _config.AtomError("negative_prompt must contain at most 2000 characters")
        if any(not isinstance(value, int) or value < 256 or value > 2048 or value % 64 for value in (width, height)):
            raise _config.AtomError("width and height must be multiples of 64 between 256 and 2048")
        if not isinstance(steps, int) or not 1 <= steps <= 30:
            raise _config.AtomError("steps must be between 1 and 30")
        if not isinstance(seed, int) or isinstance(seed, bool) or not -1 <= seed <= 4294967295:
            raise _config.AtomError("seed must be -1 for random or an integer from 0 to 4294967295")
        components = self._profile_model_files("image")
        profile = self.server.config["image"]["default_profile"]
        runtime_release = _deployment.release_managed_text_runtime_for_image(self.server.workspace)
        gpu = _system.nvidia_info()
        minimum_free_mb = int(self.server.config.get("gpu", {}).get("minimum_free_memory_mb", 1280))
        if gpu.get("available") and (gpu.get("memory_free_mb") or 0) < minimum_free_mb:
            raise _config.AtomError(f"GPU memory is busy: image generation needs {minimum_free_mb} MB free; {gpu.get('memory_free_mb')} MB is free", 429, "gpu_busy")
        payload = {"prompt": prompt.strip(), "negative_prompt": negative_prompt.strip(), "width": width, "height": height, "seed": seed, "batch_count": 1,
                   "sample_params": {"sample_steps": steps, "guidance": {"txt_cfg": 1.0}},
                   "model": {"recipe": "z-image-turbo", "models": components}}
        result = self._native_generation("img_gen", payload, collect_gpu=True)
        images = result.get("result", {}).get("images")
        if not isinstance(images, list) or not images or not isinstance(images[0], dict) or not isinstance(images[0].get("b64_json"), str):
            raise _config.AtomError("stable-diffusion.cpp returned no image", 502, "image_response_invalid")
        source = images[0].get("source") if isinstance(images[0].get("source"), dict) else {}
        resolved_seed = source.get("seed")
        response = {"status": "completed", "profile": profile, "seed": seed, "data": [{"b64_json": images[0]["b64_json"]}], "gpu_metrics": result.get("_atom_gpu_metrics", {}), "resource_policy": {"text_runtime_release": runtime_release, "minimum_free_memory_mb": minimum_free_mb, "free_memory_before_generation_mb": gpu.get("memory_free_mb")}}
        if isinstance(resolved_seed, int):
            response["resolved_seed"] = resolved_seed
        return response

    def _profile_model_files(self, kind: str, profile_id: str | None = None) -> dict[str, str]:
        config = self.server.config[kind]
        profile_id = profile_id or config["default_profile"]
        profile = config.get("profiles", {}).get(profile_id)
        if not isinstance(profile, dict):
            raise _config.AtomError(f"Configured {kind} profile is not registered", 500, f"{kind}_registry_error")
        models_root = (self.server.workspace / "models").resolve()
        result = {}
        for slot, definition in profile.get("components", {}).items():
            path = (self.server.workspace / definition["destination"]).resolve()
            if models_root not in path.parents or not path.is_file():
                raise _config.AtomError(f"{kind.capitalize()} component is missing: {slot}. Run atom start on Windows.", 503, f"{kind}_model_unavailable")
            result[slot] = path.relative_to(models_root).as_posix()
        return result

    def _native_generation(self, mode: str, payload: dict, collect_gpu: bool = False) -> dict:
        probe = _system.image_probe(self.server.config)
        if not probe["model_api"]:
            with self.server.image_runtime_lock:  # one request starts it; the others wait and find it running
                if not _system.image_probe(self.server.config)["model_api"]:
                    _config.log_event("image runtime is down: starting it")
                    try:
                        _deployment.ensure_image_runtime(self.server.workspace, self.server.config)
                    except _config.AtomError:
                        raise
                    except Exception as failure:  # noqa: BLE001 - whatever keeps it down is reported to the client
                        raise _config.AtomError(f"stable-diffusion.cpp could not be started: {failure}", 503, "image_runtime_unavailable") from failure
            probe = _system.image_probe(self.server.config)
        if not probe["model_api"]:
            raise _config.AtomError("stable-diffusion.cpp is not ready. Check atom status and logs/stable-diffusion.log.", 503, "image_runtime_unavailable")
        status, job = _system.image_request(self.server.config, "POST", f"/sdcpp/v1/{mode}", payload)
        job_id = job.get("id")
        if status >= 400 or not isinstance(job_id, str):
            raise _config.AtomError(f"stable-diffusion.cpp rejected the {mode} request: {job}", 502, f"{mode}_failed")
        _config.log_event("generation job accepted", mode=mode, job=job_id)
        gpu_samples: list[dict[str, Any]] = []
        if collect_gpu:
            sample = _system.capture_gpu_sample(self.server.workspace)
            if sample.get("available"):
                gpu_samples.append(sample)
        owner = getattr(self, "job", None)  # the Atom job that asked for this, when one did
        deadline = time.monotonic() + (min(7200.0, owner.deadline_seconds) if owner is not None else 7200.0)
        next_progress = time.monotonic() + 30
        while time.monotonic() < deadline:
            if owner is not None:
                owner.check_cancelled()
            poll_status, result = _system.image_request(self.server.config, "GET", f"/sdcpp/v1/jobs/{urllib.parse.quote(job_id)}")
            if owner is not None:
                progress = result.get("progress")
                done, total = (progress.get("completed"), progress.get("total")) if isinstance(progress, dict) else (None, None)
                owner.report(done / total if isinstance(done, (int, float)) and isinstance(total, (int, float)) and total else None, str(result.get("status", "generating")))
            if poll_status >= 400:
                raise _config.AtomError(f"Could not read generation job status: {result}", 502, f"{mode}_failed")
            if result.get("status") == "completed":
                _config.log_event("generation job completed", mode=mode, job=job_id)
                if collect_gpu:
                    sample = _system.capture_gpu_sample(self.server.workspace)
                    if sample.get("available"):
                        gpu_samples.append(sample)
                    result["_atom_gpu_metrics"] = _system.summarize_gpu_samples(gpu_samples)
                return result
            if result.get("status") in ("failed", "cancelled"):
                error = result.get("error", {})
                _config.log_event("generation job failed", mode=mode, job=job_id, reason=error.get("message", "unknown runtime error"))
                raise _config.AtomError(f"{mode} {result.get('status')}: {error.get('message', 'unknown runtime error')}", 502, f"{mode}_failed")
            if time.monotonic() >= next_progress:
                _config.log_event("generation job progress", mode=mode, job=job_id, status=result.get("status", "running"), progress=result.get("progress", "unknown"))
                next_progress = time.monotonic() + 30
            if collect_gpu:
                sample = _system.capture_gpu_sample(self.server.workspace)
                if sample.get("available"):
                    gpu_samples.append(sample)
            time.sleep(_config.GPU_SAMPLE_INTERVAL_SECONDS if collect_gpu else 2)
        raise _config.AtomError(f"{mode} generation timed out after two hours", 504, f"{mode}_timeout")

    def _video(self, body: dict) -> None:
        video_config = self.server.config.get("video", {})
        if not video_config.get("enabled", False):
            raise _config.AtomError("Video generation is disabled by Atom configuration.", 503, "video_generation_disabled")
        prompt = body.get("prompt")
        negative_prompt = body.get("negative_prompt", "static shot, frozen frame, no visible motion, locked camera, abrupt cuts, flicker, warped anatomy, duplicate people, text, logo, watermark")
        width, height = body.get("width", 832), body.get("height", 480)
        frames, fps, steps = body.get("video_frames", 33), body.get("fps", 16), body.get("steps", 20)
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 2000:
            raise _config.AtomError("prompt must contain 1 to 2000 characters")
        if not isinstance(negative_prompt, str) or len(negative_prompt) > 2000:
            raise _config.AtomError("negative_prompt must contain at most 2000 characters")
        if any(not isinstance(value, int) or value % 16 for value in (width, height)) or width > 1280 or height > 720 or width < 256 or height < 256:
            raise _config.AtomError("width and height must be multiples of 16 between 256x256 and 1280x720")
        if not isinstance(frames, int) or not 5 <= frames <= 81 or not isinstance(fps, int) or not 1 <= fps <= 30:
            raise _config.AtomError("video_frames must be 5 to 81 and fps must be 1 to 30")
        if not isinstance(steps, int) or not 1 <= steps <= 50:
            raise _config.AtomError("steps must be between 1 and 50")
        init_image = body.get("init_image")
        if init_image is not None:
            if not isinstance(init_image, str) or len(init_image) > ((_config.MAX_INIT_IMAGE_BYTES * 4 // 3) + 8):
                raise _config.AtomError("init_image must be a base64 PNG or JPEG no larger than 12 MB")
            try:
                image_bytes = base64.b64decode(init_image, validate=True)
            except (ValueError, TypeError) as error:
                raise _config.AtomError("init_image must be valid base64 PNG or JPEG") from error
            if len(image_bytes) > _config.MAX_INIT_IMAGE_BYTES or not (image_bytes.startswith(b"\x89PNG\r\n\x1a\n") or image_bytes.startswith(b"\xff\xd8\xff")):
                raise _config.AtomError("init_image must be a PNG or JPEG no larger than 12 MB")
        profile_id = str(video_config.get("image_to_video_profile")) if init_image is not None else str(video_config.get("default_profile", ""))
        video_states = _config.load_state(self.server.workspace).get("video_profiles", {})
        video_state = video_states.get(profile_id) if isinstance(video_states, dict) else None
        if not isinstance(video_state, dict):
            legacy_state = _config.load_state(self.server.workspace).get("video_profile", {})
            legacy_id = legacy_state.get("id") if isinstance(legacy_state, dict) else None
            is_default_profile = profile_id == str(video_config.get("default_profile", ""))
            video_state = legacy_state if isinstance(legacy_state, dict) and legacy_id in (None, profile_id) and is_default_profile else {}
        if not video_state.get("ready"):
            task = "Image-to-video" if init_image is not None else "Video"
            raise _config.AtomError(f"{task} model is not installed. Run atom start on Windows.", 503, "video_model_unavailable")
        profile = video_config.get("profiles", {}).get(profile_id)
        if not isinstance(profile, dict):
            raise _config.AtomError(f"Video profile is not registered: {profile_id}", 500, "video_registry_error")
        if not _system.video_profile_catalogued(self.server.config, profile_id, _system.image_model_catalog_paths(self.server.config)):
            raise _config.AtomError("Video model is not registered with stable-diffusion.cpp. Run atom start on Windows.", 503, "video_model_unavailable")
        model_files = self._profile_model_files("video", profile_id)
        payload = {
            "prompt": prompt.strip(), "negative_prompt": negative_prompt.strip(),
            "width": width, "height": height, "video_frames": frames, "fps": fps,
            "seed": -1, "output_format": "webm",
            "sample_params": {"scheduler": "discrete", "sample_method": "euler", "sample_steps": steps,
                              "guidance": {"txt_cfg": 6.0, "img_cfg": 5.0, "distilled_guidance": 3.5}},
            "model": {"recipe": profile.get("recipe", "wan21-t2v"), "models": model_files}
        }
        if init_image is not None:
            payload["init_image"] = init_image
        _config.log_event("video generation requested", profile=profile_id, frames=frames, resolution=f"{width}x{height}")
        result = self._native_generation("vid_gen", payload)
        media = result.get("result", {})
        encoded = media.get("b64_json") if isinstance(media, dict) else None
        if not isinstance(encoded, str) or media.get("mime_type") != "video/webm":
            raise _config.AtomError("stable-diffusion.cpp returned no WebM video", 502, "video_response_invalid")
        self._json(200, {"status": "completed", "profile": profile_id, "mime_type": "video/webm", "fps": media.get("fps", fps), "frame_count": media.get("frame_count", frames), "b64_json": encoded})
        _config.log_event("video generation completed", profile=profile_id, frames=media.get("frame_count", frames))


JobShim._generate_image = AtomHandler._generate_image
JobShim._profile_model_files = AtomHandler._profile_model_files
JobShim._native_generation = AtomHandler._native_generation
