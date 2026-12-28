from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from . import config as _config
from . import processes as _processes
from . import system as _system
from .voice_runtime import VoiceRuntimeManager


class DeploymentManager:
    def __init__(self, workspace: Path, config: dict):
        self.workspace, self.config, self.lock = workspace, config, threading.Lock()

    def start(self, kind: str, target: str) -> dict:
        if kind not in ("runtime", "model"):
            raise _config.AtomError("type must be runtime or model")
        group = "runtimes" if kind == "runtime" else "models"
        definition = self.config.get("deployments", {}).get(group, {}).get(target)
        if not isinstance(definition, dict):
            raise _config.AtomError("Deployment target is not approved", 400, "unknown_deployment")
        with self.lock:
            state = _config.load_state(self.workspace)
            now = int(time.time())
            active_jobs = [(job_id, job) for job_id, job in state.get("jobs", {}).items() if isinstance(job, dict) and job.get("status") in ("pending", "running")]
            for active_id, active_job in active_jobs:
                owner_pid = active_job.get("owner_pid")
                owner_marker = active_job.get("owner_marker")
                owner_record = {"pid": owner_pid, "marker": owner_marker} if isinstance(owner_pid, int) and isinstance(owner_marker, str) else None
                owner_alive = bool(owner_record and _processes.is_owned_process(owner_record, owner_pid))
                if owner_record is None:
                    # Legacy deployment records had no owner identity. Associate one only
                    # with a currently running bootstrap/server that predates the job.
                    for candidate in (state.get("bootstrap"), state.get("server")):
                        if not isinstance(candidate, dict) or not isinstance(candidate.get("pid"), int) or not isinstance(candidate.get("marker"), str):
                            continue
                        if int(active_job.get("created_at", 0)) >= int(candidate.get("started_at", now + 1)) and _processes.is_owned_process(candidate, candidate["pid"]):
                            owner_alive = True
                            break
                if owner_alive:
                    raise _config.AtomError("Another deployment is active", 409, "deployment_busy")
                active_job.update(status="failed", completed_at=now, error="Deployment owner process is no longer running; safe to retry.")
                _config.log_event("stale deployment recovered", job=active_id, target=active_job.get("target", "unknown"))
            if active_jobs:
                _config.save_state(self.workspace, state)
            job_id = "deploy-" + uuid.uuid4().hex[:12]
            owner = state.get("bootstrap") if isinstance(state.get("bootstrap"), dict) and state["bootstrap"].get("pid") == os.getpid() else state.get("server")
            owner_marker = owner.get("marker") if isinstance(owner, dict) and owner.get("pid") == os.getpid() else None
            state.setdefault("jobs", {})[job_id] = {"id": job_id, "type": kind, "target": target, "status": "pending", "created_at": now, "owner_pid": os.getpid(), "owner_marker": owner_marker}
            _config.save_state(self.workspace, state)
            threading.Thread(target=self._run, args=(job_id, kind, target, definition), daemon=True).start()
            return state["jobs"][job_id]

    def _update(self, job_id: str, **changes: Any) -> None:
        state = _config.load_state(self.workspace); state["jobs"][job_id].update(changes); _config.save_state(self.workspace, state)

    def _run(self, job_id: str, kind: str, target: str, definition: dict) -> None:
        self._update(job_id, status="running", started_at=int(time.time()))
        _config.log_event("deployment started", type=kind, target=target)
        try:
            if kind == "runtime":
                found = _system.find_llama_server(self.config, self.workspace)
                if found:
                    self._install_runtime_companions(definition, Path(found))
                    state = _config.load_state(self.workspace); state["runtime"] = {"executable": found, "managed": bool(definition.get("version")), "version": definition.get("version")}; _config.save_state(self.workspace, state)
                else:
                    self._download_runtime(definition)
            else:
                self._download_model(target, definition)
            self._update(job_id, status="completed", completed_at=int(time.time()))
            _config.log_event("deployment completed", type=kind, target=target)
        except Exception as error:
            self._update(job_id, status="failed", completed_at=int(time.time()), error=str(error))
            _config.log_event("deployment failed", type=kind, target=target, reason=str(error))

    def _download(self, definition: dict, target: Path) -> Path:
        url, expected = definition.get("url"), definition.get("sha256")
        if not isinstance(url, str) or not url.startswith("https://") or not isinstance(expected, str):
            raise _config.AtomError("Deployment lacks a verified HTTPS artifact", 500, "deployment_registry_error")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".part")
        try:
            with urllib.request.urlopen(url, timeout=300) as source, temporary.open("wb") as output:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk: break
                    output.write(chunk)
            if not _system.verify_checksum(temporary, expected):
                raise _config.AtomError("Artifact checksum does not match", 502, "checksum_mismatch")
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return target

    def _download_model(self, target: str, definition: dict) -> None:
        destination = (self.workspace / definition["destination"]).resolve()
        models = (self.workspace / "models").resolve()
        if models not in destination.parents:
            raise _config.AtomError("Model destination is outside workspace", 500, "deployment_registry_error")
        if destination.exists() and _system.verify_checksum(destination, definition["sha256"]):
            pass
        else:
            required = int(definition.get("size", 0)) + 128 * 1024 * 1024
            if shutil.disk_usage(models).free < required:
                raise _config.AtomError(f"Not enough free storage for {target}; required: {required // (1024 * 1024)} MB including temporary download space", 507, "insufficient_storage")
            self._download(definition, destination)
        if definition.get("validation") == "gguf" and not _system.valid_model_file(destination):
            raise _config.AtomError("Downloaded model failed GGUF validation", 502, "artifact_invalid")
        state = _config.load_state(self.workspace); state.setdefault("models", {})[target] = {"path": str(destination), "version": definition["version"], "managed": True}; _config.save_state(self.workspace, state)

    def _download_runtime(self, definition: dict) -> None:
        destination = self.workspace / definition.get("destination", "runtimes/runtime.zip")
        archive = destination if destination.is_file() and _system.verify_checksum(destination, definition["sha256"]) else self._download(definition, destination)
        runtime_dir = self.workspace / "runtimes" / definition.get("version", "runtime")
        if not _system.safe_extract_zip(archive, runtime_dir):
            raise _config.AtomError("Runtime archive contains an unsafe path", 502, "unsafe_archive")
        executable = next(runtime_dir.rglob("llama-server.exe"), None)
        if executable is None:
            raise _config.AtomError("Runtime archive contains no llama-server.exe", 502, "artifact_invalid")
        self._install_runtime_companions(definition, executable)
    def _install_runtime_companions(self, definition: dict, executable: Path) -> None:
        runtime_root = (self.workspace / "runtimes" / str(definition.get("version", "runtime"))).resolve()
        executable = executable.resolve()
        if runtime_root not in executable.parents:
            # User-managed llama.cpp installations own their adjacent DLLs.
            return
        for companion in definition.get("companions", []):
            required = [executable.parent / name for name in companion.get("required_files", [])]
            if not all(path.is_file() and path.stat().st_size > 0 for path in required):
                size = int(companion.get("size", 0))
                expanded_size = int(companion.get("expanded_size", 0))
                if size and shutil.disk_usage(executable.parent).free < size + expanded_size + 128 * 1024 * 1024:
                    raise _config.AtomError("Not enough free storage for the llama.cpp CUDA runtime", 507, "insufficient_storage")
                archive_path = self.workspace / companion["destination"]
                if archive_path.is_file() and _system.verify_checksum(archive_path, companion["sha256"]):
                    archive = archive_path
                else:
                    _config.log_event("installing runtime companion", target="llama.cpp", size_mb=size // (1024 * 1024))
                    archive = self._download(companion, archive_path)
                if not _system.safe_extract_zip(archive, executable.parent):
                    raise _config.AtomError("llama.cpp CUDA archive contains an unsafe path", 502, "unsafe_archive")
            missing = [path.name for path in required if not path.is_file() or path.stat().st_size <= 0]
            if missing:
                raise _config.AtomError(f"llama.cpp CUDA runtime is missing: {', '.join(missing)}", 502, "artifact_invalid")
            _config.log_event("runtime companion ready", target="llama.cpp", files=len(required))
        state = _config.load_state(self.workspace); state["runtime"] = {"executable": str(executable), "managed": True, "version": definition.get("version")}; _config.save_state(self.workspace, state)

    def deploy_image_stack(self) -> dict[str, Path]:
        image = self.config.get("image", {})
        profile_id = str(image.get("default_profile", ""))
        profile = image.get("profiles", {}).get(profile_id)
        if not isinstance(profile, dict):
            raise _config.AtomError("Configured image profile is not registered", 500, "image_registry_error")
        runtime = self.config["deployments"]["runtimes"].get("stable-diffusion.cpp")
        if not isinstance(runtime, dict):
            raise _config.AtomError("stable-diffusion.cpp runtime is not registered", 500, "image_registry_error")
        self._download_image_runtime(runtime)
        _config.log_event("provisioning image profile", profile=profile_id)
        found = {}
        for slot, definition in profile.get("components", {}).items():
            destination = (self.workspace / definition["destination"]).resolve()
            if (self.workspace / "models").resolve() not in destination.parents:
                raise _config.AtomError("Image artifact destination is outside models", 500, "image_registry_error")
            if not destination.is_file() or not _system.verify_checksum(destination, definition["sha256"]):
                if shutil.disk_usage(destination.parent if destination.parent.exists() else self.workspace).free < definition.get("size", 0) + 1024**3:
                    raise _config.AtomError("Not enough free disk space for image profile", 507, "insufficient_storage")
                try:
                    self._download(definition, destination)
                except (OSError, urllib.error.URLError) as error:
                    raise _config.AtomError(f"Could not download image component {slot}: {error}", 502, "download_failed") from error
            if definition.get("size") and destination.stat().st_size != definition["size"]:
                raise _config.AtomError(f"Image component size mismatch: {slot}", 502, "artifact_invalid")
            if definition.get("validation") == "gguf" and not _system.valid_model_file(destination):
                raise _config.AtomError(f"Image component is not valid GGUF: {slot}", 502, "artifact_invalid")
            found[slot] = destination
            _config.log_event("image component ready", component=slot, path=destination.name)
        expected = {"diffusion_model", "clip_l", "t5xxl", "vae"} if profile.get("engine") == "flux" else {"diffusion_model", "llm", "vae"}
        if set(found) != expected:
            raise _config.AtomError(f"Image profile components must be: {', '.join(sorted(expected))}", 500, "image_registry_error")
        return found

    def deploy_video_stack(self) -> dict[str, Path]:
        video = self.config.get("video", {})
        if not video.get("enabled", False):
            state = _config.load_state(self.workspace)
            state["video_profiles"] = {}
            state["video_profile"] = {"id": "", "ready": False, "disabled": True, "components": {}}
            _config.save_state(self.workspace, state)
            _config.log_event("video model provisioning disabled by configuration")
            return {}
        profile_ids = list(dict.fromkeys(filter(None, (
            str(video.get("default_profile", "")),
            str(video.get("image_to_video_profile", "")),
        ))))
        profiles = {}
        for profile_id in profile_ids:
            profiles[profile_id] = self.deploy_video_profile(profile_id)
        default_profile = str(video.get("default_profile", ""))
        found = {}
        for profile_id, components in profiles.items():
            found[profile_id] = {key: str(value) for key, value in components.items()}
        state = _config.load_state(self.workspace)
        state["video_profiles"] = {key: {"id": key, "components": value, "ready": True} for key, value in found.items()}
        state["video_profile"] = state["video_profiles"].get(default_profile)
        _config.save_state(self.workspace, state)
        return profiles.get(default_profile, {})

    def deploy_video_profile(self, profile_id: str) -> dict[str, Path]:
        profile = self.config.get("video", {}).get("profiles", {}).get(profile_id)
        if not isinstance(profile, dict):
            raise _config.AtomError(f"Configured video profile is not registered: {profile_id}", 500, "video_registry_error")
        found = {}
        _config.log_event("provisioning video profile", profile=profile_id, mode=profile.get("mode"))
        for slot, definition in profile.get("components", {}).items():
            destination = (self.workspace / definition["destination"]).resolve()
            if (self.workspace / "models").resolve() not in destination.parents:
                raise _config.AtomError("Video artifact destination is outside models", 500, "video_registry_error")
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.is_file() or not _system.verify_checksum(destination, definition["sha256"]):
                _config.log_event("downloading video component", component=slot, size_mb=definition.get("size", 0) // (1024 * 1024))
                required = int(definition.get("size", 0)) + 128 * 1024 * 1024
                if shutil.disk_usage(destination.parent).free < required:
                    raise _config.AtomError(f"Not enough free storage for video component {slot}; required: {required // (1024 * 1024)} MB including temporary download space", 507, "insufficient_storage")
                try:
                    self._download(definition, destination)
                except (OSError, urllib.error.URLError) as error:
                    raise _config.AtomError(f"Could not download video component {slot}: {error}", 502, "download_failed") from error
            if definition.get("size") and destination.stat().st_size != definition["size"]:
                raise _config.AtomError(f"Video component size mismatch: {slot}", 502, "artifact_invalid")
            if definition.get("validation") == "gguf" and not _system.valid_model_file(destination):
                raise _config.AtomError(f"Video component is not valid GGUF: {slot}", 502, "artifact_invalid")
            found[slot] = destination
            _config.log_event("video component verified", component=slot, path=destination.name)
        if set(found) != {"diffusion_model", "t5xxl", "vae"}:
            raise _config.AtomError("Wan video profile requires diffusion_model, t5xxl, and vae", 500, "video_registry_error")
        return found

    def _download_image_runtime(self, definition: dict) -> Path:
        runtime_dir = self.workspace / "runtimes" / definition["version"]
        executable = next(runtime_dir.rglob("sd-server.exe"), None) if runtime_dir.exists() else None
        if not executable:
            archive = self._download(definition, self.workspace / definition["destination"])
            if not _system.safe_extract_zip(archive, runtime_dir):
                raise _config.AtomError("stable-diffusion.cpp archive contains an unsafe path", 502, "unsafe_archive")
            executable = next(runtime_dir.rglob("sd-server.exe"), None)
        if not executable:
            raise _config.AtomError("Runtime archive contains no sd-server.exe", 502, "artifact_invalid")
        for companion in definition.get("companions", []):
            required = [runtime_dir / name for name in companion.get("required_files", [])]
            if not all(path.is_file() for path in required):
                archive = self._download(companion, self.workspace / companion["destination"])
                if not _system.safe_extract_zip(archive, runtime_dir):
                    raise _config.AtomError("stable-diffusion.cpp CUDA archive contains an unsafe path", 502, "unsafe_archive")
            missing = [path.name for path in required if not path.is_file()]
            if missing:
                raise _config.AtomError(f"stable-diffusion.cpp CUDA runtime is missing: {', '.join(missing)}", 502, "artifact_invalid")
        state = _config.load_state(self.workspace); state["image_runtime"] = {"executable": str(executable), "version": definition["version"]}; _config.save_state(self.workspace, state)
        return executable


def wait_for_deployment(workspace: Path, job_id: str) -> dict:
    while True:
        job = _config.load_state(workspace).get("jobs", {}).get(job_id)
        if not isinstance(job, dict):
            raise _config.AtomError("Deployment job was lost", 500, "deployment_error")
        if job.get("status") == "completed":
            return job
        if job.get("status") == "failed":
            raise _config.AtomError(str(job.get("error", "Deployment failed")), 502, "deployment_error")
        time.sleep(.25)


def prepare_default_runtime(workspace: Path, config: dict, start: bool = True) -> dict | None:
    manager = DeploymentManager(workspace, config)
    for kind, target in (("runtime", "llama.cpp"), ("model", str(config["default_model"]))):
        job = manager.start(kind, target)
        wait_for_deployment(workspace, str(job["id"]))
    if start:
        return start_managed_runtime(workspace, config, str(config["default_model"]))
    return None


def prepare_catalog_models(workspace: Path, config: dict) -> None:
    manager = DeploymentManager(workspace, config)
    catalog = config.get("deployments", {}).get("models", {})
    targets = []
    for name, definition in catalog.items():
        if not isinstance(definition, dict) or definition.get("role") == "artifact":
            continue
        targets.append(name)
        companion = definition.get("mmproj_model")
        if isinstance(companion, str):
            targets.append(companion)
    for target in dict.fromkeys(targets):
        _config.log_event("checking model component", model=target)
        job = manager.start("model", target)
        wait_for_deployment(workspace, str(job["id"]))


def ensure_image_runtime(workspace: Path, config: dict) -> None:
    """Start the image runtime (stable-diffusion.cpp) from what is already installed. `atom start` does it once; when the node resumes from a suspension or the process dies,
    nobody does it again until a person goes to the Windows host, so the first image that finds it down asks for it."""
    profile = DeploymentManager(workspace, config).deploy_image_stack()  # checks the model files; it downloads only what is missing
    _system.start_image_runtime(workspace, config, profile)
    _system.refresh_image_model_catalog(config)


def prepare_services(workspace: Path) -> None:
    """Provision local services from a detached worker and persist its result."""
    config = _config.load_config(workspace)
    state = _config.load_state(workspace)
    bootstrap = state.get("bootstrap") if isinstance(state.get("bootstrap"), dict) else {}
    bootstrap_started = time.monotonic()
    state["bootstrap"] = {**bootstrap, "status": "running", "started_at": int(time.time()), "log": "logs/bootstrap.log"}
    _config.save_state(workspace, state)
    try:
        _config.log_event("preparing text runtime and model")
        prepare_default_runtime(workspace, config, start=False)
        _config.log_event("preparing all decision and extraction models")
        prepare_catalog_models(workspace, config)
        profile = DeploymentManager(workspace, config).deploy_image_stack()
        _system.start_image_runtime(workspace, config, profile)
        # Fit llama.cpp after stable-diffusion.cpp has established its actual
        # device allocation, so fit-target remains free for upcoming images.
        start_managed_runtime(workspace, config, str(config["default_model"]))
        DeploymentManager(workspace, config).deploy_video_stack()
        _config.log_event("preparing Kokoro and Whisper voice capabilities")
        VoiceRuntimeManager(workspace).install()
        _system.refresh_image_model_catalog(config)
    except Exception as error:
        state = _config.load_state(workspace)
        state["bootstrap"] = {"status": "failed", "completed_at": int(time.time()), "elapsed_ms": round((time.monotonic() - bootstrap_started) * 1000), "detail": str(error), "log": "logs/bootstrap.log"}
        _config.save_state(workspace, state)
        _config.log_event("service preparation failed", elapsed_ms=state["bootstrap"]["elapsed_ms"], reason=str(error))
        return
    state = _config.load_state(workspace)
    state["bootstrap"] = {"status": "ready", "completed_at": int(time.time()), "elapsed_ms": round((time.monotonic() - bootstrap_started) * 1000)}
    _config.save_state(workspace, state)
    _config.log_event("service preparation completed", elapsed_ms=state["bootstrap"]["elapsed_ms"])


def start_managed_runtime(workspace: Path, config: dict, model: str) -> dict:
    state = _config.load_state(workspace)
    active = state.get("runtime_process")
    probe = _system.runtime_probe(config)
    _config.log_event("llama-server local probe", model=model, endpoint=probe["endpoint"], port_open=probe["port_open"], health=probe["health"], models=probe["models"], model_available=model in probe["model_ids"])
    if _system.runtime_ready_for_model(probe, model):
        _config.log_event("llama-server ready", model=model, action="reused")
        return {**(active if isinstance(active, dict) else {}), "managed": bool(active), "reused": True, "probe": probe}
    if isinstance(active, dict) and _processes.pid_alive(active.get("pid", -1)):
        if not probe["port_open"]:
            # A live PID with no listener cannot prevent recovery. Leave it alone and replace the stale Atom record.
            state["runtime_process"] = None
            _config.save_state(workspace, state)
            _config.log_event("stale runtime record ignored", pid=active.get("pid"), model=active.get("model"), reason="local port is closed")
        else:
            try:
                stop_managed_runtime(workspace)
                reason = "model switch" if active.get("model") != model else "unhealthy API"
                _config.log_event("llama-server restarting", model=model, reason=reason)
            except _config.AtomError as error:
                _config.log_event("llama-server restart blocked", model=model, pid=active.get("pid"), reason=str(error))
                raise _config.AtomError(f"llama-server listens on {probe['endpoint']} but Atom could not safely switch or restart it: {error}. See logs/llama-server.log.", 503, "runtime_unavailable") from error
    registered = state.get("models", {}).get(model)
    executable = _system.find_llama_server(config, workspace)
    if not registered or not Path(registered.get("path", "")).is_file(): raise _config.AtomError("Model is not installed", 404, "model_not_found")
    if not executable: raise _config.AtomError("llama-server is not installed", 503, "runtime_unavailable")
    command = [executable, "-m", registered["path"], "--host", "127.0.0.1", "--port", "8080", "--no-webui", "--alias", model]
    definition = config.get("deployments", {}).get("models", {}).get(model, {})
    mmproj_name = definition.get("mmproj_model") if isinstance(definition, dict) else None
    if isinstance(mmproj_name, str):
        mmproj = _config.load_state(workspace).get("models", {}).get(mmproj_name, {})
        if not Path(str(mmproj.get("path", ""))).is_file():
            raise _config.AtomError(f"Required model component is not installed: {mmproj_name}", 503, "model_component_missing")
        command.extend(["--mmproj", str(mmproj["path"])])
    if model == "d1-omni-600m":
        command.extend(["--batch-size", "4096", "--ubatch-size", "4096"])
    fit_target = int(config.get("gpu", {}).get("image_reserve_memory_mb", 2304))
    help_text = _system.runtime_help_text(executable)
    model_profile = config.get("runtime", {}).get("model_profiles", {}).get(model, {})
    if not isinstance(model_profile, dict):
        model_profile = {}
    tuning_args, tuning = _system.llama_tuning_args(model_profile, help_text, bool(config.get("gpu", {}).get("enabled")), fit_target)
    command.extend(tuning_args)
    logs = workspace / "logs"; logs.mkdir(exist_ok=True)
    log = (logs / "llama-server.log").open("ab")
    log_offset = log.tell()
    creation = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    _config.log_event("starting llama-server", model=model, endpoint=config["runtime"]["endpoint"])
    _config.log_event("llama-server GPU policy", model=model, live_free_memory_mb=_system.nvidia_info().get("memory_free_mb"), image_reserve_mb=fit_target, applied=tuning["applied"], unsupported=tuning["unsupported"])
    service_started = time.monotonic()
    try:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, creationflags=creation, cwd=str(workspace))
    finally:
        log.close()
    state["runtime_process"] = {"pid": process.pid, "marker": Path(executable).name, "executable": str(Path(executable).resolve()), "managed": True, "model": model, "started_at": int(time.time()), "log_offset": log_offset, "fit_target_mb": tuning["applied"].get("fit_target_mb", 0), "tuning": tuning}; _config.save_state(workspace, state)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        probe = _system.runtime_probe(config)
        if _system.runtime_ready_for_model(probe, model):
            acceleration = _system.llama_acceleration_status(config, workspace)
            state = _config.load_state(workspace)
            if isinstance(state.get("runtime_process"), dict):
                state["runtime_process"]["acceleration"] = acceleration
                state["runtime_process"]["startup_elapsed_ms"] = round((time.monotonic() - service_started) * 1000)
                state["runtime_process"]["gpu_free_memory_on_ready_mb"] = _system.nvidia_info().get("memory_free_mb")
                _config.save_state(workspace, state)
            _config.log_event("llama-server ready", model=model, action="started", pid=process.pid, startup_elapsed_ms=state["runtime_process"].get("startup_elapsed_ms"), gpu_free_memory_mb=state["runtime_process"].get("gpu_free_memory_on_ready_mb"))
            _config.log_event("llama-server acceleration", model=model, status=acceleration["status"], device=acceleration.get("device"), offloaded_layers=acceleration.get("offloaded_layers"))
            return {**state["runtime_process"], "probe": probe}
        if process.poll() is not None: break
        time.sleep(.25)
    try:
        stop_managed_runtime(workspace)
    except _config.AtomError as error:
        _config.log_event("runtime cleanup skipped", reason=str(error))
    _config.log_event("llama-server API did not become ready", model=model, log=str(workspace / "logs" / "llama-server.log"))
    raise _config.AtomError("Managed llama-server did not become ready", 503, "runtime_unavailable")


def release_managed_text_runtime_for_image(workspace: Path, wait_seconds: float = 10.0) -> dict[str, Any]:
    """Release only Atom-owned llama.cpp VRAM before a prioritized image job."""
    state = _config.load_state(workspace)
    record = state.get("runtime_process")
    if not isinstance(record, dict):
        return {"stopped": False, "reason": "no_managed_runtime"}
    if not record.get("managed"):
        return {"stopped": False, "reason": "runtime_not_managed"}
    pid = record.get("pid")
    model = record.get("model")
    started = time.monotonic()
    if not isinstance(pid, int) or not _processes.pid_alive(pid):
        state["runtime_process"] = None
        _config.save_state(workspace, state)
        _config.log_event("stale text runtime record cleared for image", model=model, pid=pid)
        return {"stopped": False, "reason": "stale_runtime_record"}
    stop_managed_runtime(workspace)
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while isinstance(pid, int) and _processes.pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    still_alive = isinstance(pid, int) and _processes.pid_alive(pid)
    free_mb = _system.nvidia_info().get("memory_free_mb")
    _config.log_event("text runtime released for image", model=model, pid=pid, stopped=not still_alive,
              elapsed_ms=round((time.monotonic() - started) * 1000), gpu_free_memory_mb=free_mb)
    if still_alive:
        raise _config.AtomError("Atom stopped llama-server but it still holds resources; image generation was not started. Check logs/bootstrap.log.", 503, "runtime_shutdown_timeout")
    return {"stopped": True, "model": model, "elapsed_ms": round((time.monotonic() - started) * 1000), "gpu_free_memory_mb": free_mb}


def stop_managed_runtime(workspace: Path) -> bool:
    state = _config.load_state(workspace); record = state.get("runtime_process")
    if not record: return False
    pid = record.get("pid")
    runtime = state.get("runtime") if isinstance(state.get("runtime"), dict) else {}
    expected_executable = runtime.get("executable") if isinstance(runtime.get("executable"), str) else None
    # Older Atom records did not store an executable path. Compare the live process to the registered runtime before stopping it.
    observed_executable = _processes.process_executable(pid) if isinstance(pid, int) else None
    if not _processes.is_owned_process(record, pid, expected_executable):
        _config.log_event("runtime ownership verification failed", pid=pid, expected=expected_executable or "unknown", observed=observed_executable or "unavailable")
        raise _config.AtomError("Cannot verify runtime process ownership", 409, "process_not_owned")
    if os.name == "nt": subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else: os.kill(pid, signal.SIGTERM)
    state["runtime_process"] = None; _config.save_state(workspace, state); return True


