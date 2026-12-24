#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 GLYFO LABS LLC
"""Atom-managed CPU and GPU HyperFrames Producer services."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_PROJECT_FILES = 512
# HyperFrames returns MP4s through the Atom JSON API as base64. Keep this
# limit high enough for production masters while bounding memory use.
MAX_OUTPUT_BYTES = 256 * 1024 * 1024
MAX_RENDER_WORKERS = 8  # browser pages that may capture at once: more than the processors of the node do not help
MAX_RENDER_MS = 4 * 60 * 60 * 1000
START_TIMEOUT_SECONDS = 30
SERVICE_PORTS = {"cpu": 9187, "gpu": 9189}
RUNTIME_PACKAGES = ("@hyperframes/producer", "@hyperframes/engine", "hyperframes")


def _clear_directory(path: Path) -> None:
    """Delete every child in an Atom-owned transient directory."""
    path.mkdir(parents=True, exist_ok=True)
    for item in path.iterdir():
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item, ignore_errors=True)
        else:
            item.unlink(missing_ok=True)


def pump_log(stream: Any, path: Path) -> None:
    """Copy the output of the render service to its log, one line at a time, with the time of each line."""
    with path.open("ab") as log:
        for line in iter(stream.readline, b""):
            log.write(time.strftime("[%Y-%m-%d %H:%M:%S] ").encode("ascii") + line.rstrip(b"\r\n") + b"\n")
            log.flush()


class HyperFramesServiceError(ValueError):
    def __init__(self, message: str, code: str = "hyperframes_error", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def _configured_hyperframes_version(config: dict[str, Any]) -> str:
    value = config.get("hyperframes", {}).get("version") if isinstance(config.get("hyperframes"), dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else "unknown"


def _installed_hyperframes_packages(workspace: Path) -> dict[str, str | None]:
    root = workspace / "hyperframes" / "node_modules"
    installed: dict[str, str | None] = {}
    for package in RUNTIME_PACKAGES:
        try:
            manifest = json.loads((root.joinpath(*package.split("/")) / "package.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            installed[package] = None
            continue
        version = manifest.get("version") if isinstance(manifest, dict) else None
        installed[package] = version if isinstance(version, str) and version else None
    return installed


def _http_json(url: str, *, token: str | None = None, body: dict[str, Any] | None = None, timeout: float = 30, request_id: str | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    if request_id:
        headers["X-Request-ID"] = request_id
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise HyperFramesServiceError("HyperFrames Producer returned an oversized control response", "producer_response_too_large", 502)
            return response.status, json.loads(raw or b"{}")
    except urllib.error.HTTPError as error:
        try:
            details = json.loads(error.read(1024 * 1024) or b"{}")
        except (OSError, json.JSONDecodeError):
            details = {}
        message = details.get("error") or details.get("message") or f"HyperFrames Producer returned HTTP {error.code}"
        raise HyperFramesServiceError(str(message)[:1000], "producer_request_failed", 502) from error
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as error:
        raise HyperFramesServiceError(f"HyperFrames Producer is unavailable: {error}", "producer_unavailable", 503) from error


def _ffmpeg_features() -> dict[str, Any]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        return {"available": False, "ffmpeg": bool(ffmpeg), "ffprobe": bool(ffprobe), "nvenc": False}
    try:
        result = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=20, check=False)
        encoders = result.stdout + result.stderr
    except (OSError, subprocess.TimeoutExpired):
        encoders = ""
        result = None
    version = None
    try:
        version_result = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True, timeout=10, check=False)
        version = version_result.stdout.splitlines()[0] if version_result.stdout else None
    except (OSError, subprocess.TimeoutExpired):
        pass
    ffprobe_ok = False
    try:
        probe_result = subprocess.run([ffprobe, "-version"], capture_output=True, text=True, timeout=10, check=False)
        ffprobe_ok = probe_result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        pass
    encoder_lines = encoders.splitlines()
    software_h264 = any(re.search(r"\blibx264\b", line) for line in encoder_lines)
    nvenc = any(re.search(r"\bh264_nvenc\b", line) for line in encoder_lines)
    ffmpeg_ok = bool(result and result.returncode == 0)
    return {"available": bool(encoders) and ffmpeg_ok and ffprobe_ok, "ffmpeg": ffmpeg_ok, "ffprobe": ffprobe_ok, "h264_software": software_h264, "nvenc": nvenc, "version": version}


def _select_video_encoder(provider: str, ffmpeg: dict[str, Any], gpu_encode: bool | None = None) -> dict[str, Any]:
    """Choose H.264 encoding independently from the browser rendering mode."""
    if gpu_encode is not None and not isinstance(gpu_encode, bool):
        raise HyperFramesServiceError("gpu_encode must be a boolean", "render_input_invalid")
    if gpu_encode is True:
        use_gpu = True
    elif gpu_encode is False:
        use_gpu = False
    else:
        # Prefer software encoding for CPU jobs. The pinned LGPL FFmpeg build
        # omits libx264, so use NVENC when it is the only supported H.264 path.
        use_gpu = provider == "gpu" or not ffmpeg.get("h264_software")
    if use_gpu and ffmpeg.get("nvenc"):
        return {"encoder": "h264_nvenc", "gpu_encoding": True}
    if not use_gpu and ffmpeg.get("h264_software"):
        return {"encoder": "libx264", "gpu_encoding": False}
    if use_gpu and gpu_encode is True:
        raise HyperFramesServiceError("GPU H.264 encoding was requested, but FFmpeg does not provide h264_nvenc", "video_encoder_unavailable", 503)
    if gpu_encode is False:
        raise HyperFramesServiceError("Software H.264 encoding was requested, but FFmpeg does not provide libx264", "video_encoder_unavailable", 503)
    if ffmpeg.get("h264_software"):
        return {"encoder": "libx264", "gpu_encoding": False}
    if ffmpeg.get("nvenc"):
        return {"encoder": "h264_nvenc", "gpu_encoding": True}
    raise HyperFramesServiceError("FFmpeg has no supported H.264 encoder. Install an FFmpeg build with libx264 or NVIDIA NVENC.", "video_encoder_unavailable", 503)


def _producer_render_body(
    mode: str,
    project: Path,
    output_path: Path,
    *,
    entry_file: str,
    fps: int,
    quality: str,
    render_ms: int,
    gpu_encoding: bool,
    workers: int = 1,
    capture: str = "screenshot",
) -> dict[str, Any]:
    """Build a Producer request; use its supported screenshot route for GPU renders.

    `workers` is the number of browser pages that capture frames at the same time (each takes a stretch of the frames). `capture` is `screenshot` (a screenshot of the page for every
    frame, the route that works on this node) or `fast` (the Producer chooses its own route, which captures the canvas directly and failed at frame 0 on this GPU node with 0.10.15)."""
    body = {
        "projectDir": str(project), "entryFile": entry_file, "fps": fps,
        "quality": quality, "format": "mp4", "workers": workers,
        "maxRenderMs": render_ms, "bestEffort": False, "gpu": gpu_encoding,
        "outputPath": str(output_path), "debug": False,
    }
    if mode == "gpu" and capture == "screenshot":
        # Keep WebGL hardware rendering and NVENC; avoid the drawElement capture
        # path that failed at frame 0 on this Windows GPU node.
        body["forceScreenshot"] = True
    return body


def _extract_project(encoded: Any, projects_root: Path) -> tuple[Path, str]:
    if not isinstance(encoded, str) or not encoded or len(encoded) > ((MAX_ARCHIVE_BYTES + 2) // 3) * 4:
        raise HyperFramesServiceError("input.project_zip_b64 must contain a ZIP archive no larger than 64 MB", "project_archive_invalid")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as error:
        raise HyperFramesServiceError("input.project_zip_b64 is not valid base64", "project_archive_invalid") from error
    if not data or len(data) > MAX_ARCHIVE_BYTES:
        raise HyperFramesServiceError("HyperFrames project archive must be between 1 byte and 64 MB", "project_archive_invalid")
    digest = hashlib.sha256(data).hexdigest()
    work = Path(tempfile.mkdtemp(prefix="atom-render-", dir=projects_root))
    try:
        with zipfile.ZipFile(__import__("io").BytesIO(data)) as archive:
            entries = archive.infolist()
            if not entries or len(entries) > MAX_PROJECT_FILES:
                raise HyperFramesServiceError(f"HyperFrames project must contain 1–{MAX_PROJECT_FILES} files", "project_archive_invalid")
            total = 0
            names: set[str] = set()
            for entry in entries:
                raw_name = entry.filename.replace("\\", "/")
                path = PurePosixPath(raw_name)
                mode = (entry.external_attr >> 16) & 0xFFFF
                windows_parts = [part.rstrip(" .") for part in path.parts]
                reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{index}" for index in range(1, 10)), *(f"LPT{index}" for index in range(1, 10))}
                if (not raw_name or raw_name.startswith("/") or re.match(r"^[A-Za-z]:", raw_name)
                        or any(part in {"", ".", ".."} for part in path.parts)
                        or any(":" in part or not part or part != original or part.split(".", 1)[0].upper() in reserved for part, original in zip(windows_parts, path.parts, strict=False))
                        or "\x00" in raw_name or stat.S_ISLNK(mode)):
                    raise HyperFramesServiceError("HyperFrames project contains an unsafe archive path", "project_archive_invalid")
                normalized = path.as_posix()
                normalized_key = normalized.casefold()
                if normalized_key in names:
                    raise HyperFramesServiceError("HyperFrames project archive contains duplicate paths", "project_archive_invalid")
                names.add(normalized_key)
                if entry.is_dir():
                    continue
                if entry.flag_bits & 1:
                    raise HyperFramesServiceError("Encrypted HyperFrames project files are not supported", "project_archive_invalid")
                if entry.file_size < 0 or entry.file_size > MAX_EXPANDED_BYTES:
                    raise HyperFramesServiceError("A HyperFrames project file exceeds the expanded-size limit", "project_archive_invalid")
                total += entry.file_size
                if total > MAX_EXPANDED_BYTES:
                    raise HyperFramesServiceError("Expanded HyperFrames project exceeds 256 MB", "project_archive_invalid")
                if entry.compress_size == 0 and entry.file_size > 0 or entry.compress_size > 0 and entry.file_size > entry.compress_size * 1000:
                    raise HyperFramesServiceError("HyperFrames project archive has an unsafe compression ratio", "project_archive_invalid")
            if "index.html" not in names:
                raise HyperFramesServiceError("HyperFrames project archive must contain index.html at its root", "project_archive_invalid")
            for entry in entries:
                if entry.is_dir():
                    (work / Path(*PurePosixPath(entry.filename.replace("\\", "/")).parts)).mkdir(parents=True, exist_ok=True)
                    continue
                target = work / Path(*PurePosixPath(entry.filename.replace("\\", "/")).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(entry) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output, 1024 * 1024)
        return work, digest
    except (OSError, zipfile.BadZipFile, RuntimeError) as error:
        shutil.rmtree(work, ignore_errors=True)
        if isinstance(error, HyperFramesServiceError):
            raise
        raise HyperFramesServiceError(f"Could not unpack HyperFrames project: {error}", "project_archive_invalid") from error
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise


def _probe_mp4(path: Path) -> dict[str, Any]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise HyperFramesServiceError("FFprobe is required to validate HyperFrames output", "ffmpeg_unavailable", 503)
    try:
        result = subprocess.run([ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)], capture_output=True, text=True, timeout=60, check=False)
        metadata = json.loads(result.stdout) if result.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
        raise HyperFramesServiceError(f"Could not inspect HyperFrames MP4: {error}", "render_output_invalid", 502) from error
    video = next((stream for stream in metadata.get("streams", []) if stream.get("codec_type") == "video"), None)
    try:
        duration = float(metadata.get("format", {}).get("duration", 0))
    except (TypeError, ValueError):
        duration = 0.0
    if result.returncode or not video or path.stat().st_size < 256 or duration <= 0:
        raise HyperFramesServiceError("HyperFrames did not produce a decodable video with a valid duration", "render_output_invalid", 502)
    return {"codec": video.get("codec_name"), "width": video.get("width"), "height": video.get("height"), "frame_rate": video.get("avg_frame_rate"), "duration_seconds": round(duration, 3), "bytes": path.stat().st_size}


def _validate_output_size(size: int) -> None:
    if size <= 0:
        raise HyperFramesServiceError("HyperFrames produced an empty MP4", "render_output_invalid", 502)
    if size > MAX_OUTPUT_BYTES:
        actual_mib = size / (1024 * 1024)
        limit_mib = MAX_OUTPUT_BYTES / (1024 * 1024)
        raise HyperFramesServiceError(
            f"Rendered MP4 is {actual_mib:.1f} MiB; the Atom Server transfer limit is {limit_mib:.0f} MiB. "
            "Reduce the video dimensions or duration, or raise the configured transfer limit.",
            "render_output_too_large", 413,
        )


def stop_hyperframes_processes(workspace: Path) -> tuple[bool, str | None]:
    """Stop only Producer processes whose recorded PID and command-line marker still match."""
    path = workspace / "hyperframes-processes.json"
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True, None
    if not isinstance(records, dict):
        return True, None
    from .processes import pid_alive
    for provider, record in list(records.items()):
        if not isinstance(record, dict) or not isinstance(record.get("pid"), int):
            records.pop(provider, None)
            continue
        pid = record["pid"]
        if not pid_alive(pid):
            records.pop(provider, None)
            continue
        executable = record.get("executable")
        stopped, error = _stop_owned_hyperframes_process(pid, record, executable if isinstance(executable, str) else None)
        if not stopped:
            return False, error
        records.pop(provider, None)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    # `atom stop` terminates Atom with a process-tree kill on Windows, so the
    # server's normal shutdown hook may not run. Sweep its private job roots
    # here after every recorded Producer process has been stopped safely.
    temp_root = Path(tempfile.gettempdir()) / "atom-hyperframes" / hashlib.sha256(str(workspace.resolve()).encode()).hexdigest()[:16]
    for provider in ("cpu", "gpu"):
        base = temp_root / provider
        _clear_directory(base / "projects")
        _clear_directory(base / "renders")
        (base / "runtime-report.json").unlink(missing_ok=True)
    (temp_root / "gpu-probe.json").unlink(missing_ok=True)
    return True, None


def _stop_owned_hyperframes_process(pid: int, record: dict[str, Any], executable: str | None, *, windows: bool | None = None) -> tuple[bool, str | None]:
    """Stop a recorded Producer, escalating on Windows only while ownership holds."""
    from .processes import _windows_terminate_pid, is_owned_process, pid_alive
    windows = os.name == "nt" if windows is None else windows
    if not pid_alive(pid):
        return True, None
    if not is_owned_process(record, pid, executable):
        return False, f"Cannot verify ownership of HyperFrames process {pid}; Atom left it running."
    taskkill_error = None
    try:
        if windows:
            result = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True, timeout=10, check=False)
            if result.returncode:
                taskkill_error = (result.stderr or result.stdout or f"taskkill exit code {result.returncode}").strip()
        else:
            os.kill(pid, 15)
    except (OSError, subprocess.TimeoutExpired) as error:
        taskkill_error = str(error)
    deadline = time.monotonic() + 5
    while pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if not pid_alive(pid):
        return True, None
    # The original Producer may have exited and Windows may have reused its
    # PID. Do not terminate a replacement that no longer carries Atom's marker.
    if not is_owned_process(record, pid, executable):
        return True, None
    if not windows:
        return False, f"Atom-owned HyperFrames process {pid} did not stop."
    terminated, terminate_error = _windows_terminate_pid(pid, str(record.get("marker", "")))
    if terminated:
        return True, None
    detail = terminate_error or taskkill_error or "unknown Windows process error"
    return False, f"Atom could not stop its owned HyperFrames process {pid}: {detail}."


class HyperFramesServiceManager:
    """Own two official Producer processes; Atom remains the only network-facing API."""

    def __init__(self, workspace: Path, config: dict[str, Any]):
        self.workspace = workspace.resolve()
        self.config = config
        self.lock = threading.RLock()
        self.services: dict[str, dict[str, Any]] = {}
        self.roots: dict[str, tuple[Path, Path]] = {}
        temp_root = Path(tempfile.gettempdir()) / "atom-hyperframes" / hashlib.sha256(str(self.workspace).encode()).hexdigest()[:16]
        for provider in ("cpu", "gpu"):
            base = temp_root / provider
            projects, renders = base / "projects", base / "renders"
            projects.mkdir(parents=True, exist_ok=True)
            renders.mkdir(parents=True, exist_ok=True)
            # These roots are exclusively for transient render jobs. Clear all
            # prior contents, including Producer frame workdirs left by a crash.
            for root in (projects, renders):
                _clear_directory(root)
            self.roots[provider] = projects, renders

    def _node(self) -> str | None:
        configured_env = os.environ.get("ATOM_HYPERFRAMES_NODE")
        if configured_env and Path(configured_env).is_file():
            return configured_env
        configured = self.config.get("hyperframes", {}).get("node_executable") if isinstance(self.config.get("hyperframes"), dict) else None
        return str(configured) if isinstance(configured, str) and Path(configured).is_file() else shutil.which("node")

    def _producer_script(self) -> Path:
        return self.workspace / "hyperframes" / "server.mjs"

    def _saved_processes(self) -> dict[str, Any]:
        try:
            saved = json.loads((self.workspace / "hyperframes-processes.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return saved if isinstance(saved, dict) else {}

    def _save_process_record(self, provider: str, record: dict[str, Any] | None) -> None:
        processes = self._saved_processes()
        if record is None:
            processes.pop(provider, None)
        else:
            processes[provider] = record
        path = self.workspace / "hyperframes-processes.json"
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(processes, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)

    def _stop_orphan(self, provider: str) -> None:
        from .processes import pid_alive, process_executable
        record = self._saved_processes().get(provider)
        if not isinstance(record, dict) or not isinstance(record.get("pid"), int):
            return
        pid = record["pid"]
        if not pid_alive(pid):
            self._save_process_record(provider, None)
            return
        expected = record.get("executable")
        stopped, error = _stop_owned_hyperframes_process(pid, record, expected if isinstance(expected, str) else None)
        if not stopped:
            observed = process_executable(pid)
            detail = error or f"Cannot stop process (executable {observed or 'unknown'})."
            code = "hyperframes_process_ownership" if "Cannot verify ownership" in detail else "hyperframes_process_stop_failed"
            status = 409 if code == "hyperframes_process_ownership" else 503
            raise HyperFramesServiceError(detail, code, status)
        self._save_process_record(provider, None)

    def _base(self, provider: str) -> str:
        return f"http://127.0.0.1:{SERVICE_PORTS[provider]}"

    def _runtime_version(self) -> str:
        return _configured_hyperframes_version(self.config)

    def _runtime_report(self, provider: str) -> dict[str, Any] | None:
        path = self.roots[provider][0].parent / "runtime-report.json"
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return report if isinstance(report, dict) and report.get("schema") == "atom.hyperframes-runtime/v1" else None

    def _runtime_install_error(self) -> str | None:
        expected = self._runtime_version()
        if expected == "unknown":
            return "Atom has no valid HyperFrames version pin in atom.json. Run the Atom installer again."
        packages = _installed_hyperframes_packages(self.workspace)
        missing = [name for name, version in packages.items() if version is None]
        if missing:
            return "Remote HyperFrames runtime is incomplete: missing " + ", ".join(missing) + ". Run the Atom installer again."
        mismatched = [f"{name}={version}" for name, version in packages.items() if version != expected]
        if mismatched:
            return f"Remote HyperFrames runtime version mismatch: expected {expected}; found " + ", ".join(mismatched) + ". Run the Atom installer again."
        return None

    def _gpu_probe(self) -> dict[str, Any] | None:
        report_path = self.roots["gpu"][0].parent / "gpu-probe.json"
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return report if isinstance(report, dict) and report.get("status") == "hardware" and isinstance(report.get("renderer"), str) else None

    def _start(self, provider: str) -> dict[str, Any]:
        with self.lock:
            runtime_error = self._runtime_install_error()
            if runtime_error:
                raise HyperFramesServiceError(runtime_error, "hyperframes_service_unavailable", 503)
            current = self.services.get(provider)
            if current and current["process"].poll() is None:
                try:
                    status, _ = _http_json(self._base(provider) + "/health", timeout=2)
                    if status == 200:
                        if provider == "gpu" and not self._gpu_probe():
                            raise HyperFramesServiceError("HyperFrames Chromium did not confirm hardware WebGL; remote.gpu is unavailable", "gpu_webgl_unavailable", 503)
                        return current
                except HyperFramesServiceError as error:
                    if error.code == "gpu_webgl_unavailable":
                        raise
            node, script = self._node(), self._producer_script()
            ffmpeg = _ffmpeg_features()
            if not node or not script.is_file() or not ffmpeg["available"]:
                missing = []
                if not node: missing.append("Node.js 22.20.0")
                if not ffmpeg["available"]: missing.append("FFmpeg and FFprobe")
                if not script.is_file(): missing.append("Atom HyperFrames service entrypoint")
                raise HyperFramesServiceError("Remote HyperFrames service is not installed: " + ", ".join(missing), "hyperframes_service_unavailable", 503)
            self._stop_orphan(provider)
            projects, renders = self.roots[provider]
            token = __import__("secrets").token_urlsafe(48)
            port = SERVICE_PORTS[provider]
            log_path = self.workspace / "logs" / f"hyperframes-{provider}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            env = os.environ.copy()
            env.update({
                "ATOM_HYPERFRAMES_MODE": provider,
                "ATOM_HYPERFRAMES_PORT": str(port),
                "ATOM_HYPERFRAMES_PROJECTS_DIR": str(projects),
                "ATOM_HYPERFRAMES_RENDERS_DIR": str(renders),
                "ATOM_HYPERFRAMES_AUTH_TOKEN": token,
                "ATOM_HYPERFRAMES_GPU_REPORT": str(projects.parent / "gpu-probe.json"),
                "ATOM_HYPERFRAMES_RUNTIME_REPORT": str(projects.parent / "runtime-report.json"),
                "ATOM_HYPERFRAMES_VERSION": self._runtime_version(),
                "ATOM_HYPERFRAMES_REQUIRED_GPU_VENDOR": "nvidia" if provider == "gpu" else "",
                "PRODUCER_AUTH_TOKEN": token,
                "PRODUCER_HOST": "127.0.0.1",
                "PRODUCER_PORT": str(port),
                "PRODUCER_HEALTH_PORT": str(port + 1),
                "PRODUCER_PROJECTS_DIR": str(projects),
                "PRODUCER_RENDERS_DIR": str(renders),
                "PRODUCER_BROWSER_GPU_MODE": "hardware" if provider == "gpu" else "software",
                "PRODUCER_MAX_CONCURRENT_RENDERS": "1",
                "PRODUCER_MAX_WORKERS": "1",
                "PRODUCER_CORES_PER_WORKER": str(max(1, min(4, (os.cpu_count() or 2) // 2))),
                "PRODUCER_OUTPUT_ARTIFACT_TTL_MS": "60000",
                "PRODUCER_ALLOW_DEBUG": "0",
                "PRODUCER_RESTRICT_PAGE_NETWORK": "true",
                "HYPERFRAMES_NO_TELEMETRY": "1",
                "HYPERFRAMES_CONFIG_DIR": str(self.workspace / "hyperframes" / "config"),
            })
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0) if os.name == "nt" else 0
            marker = "atom-hyperframes-" + uuid.uuid4().hex
            try:
                process = subprocess.Popen([node, str(script), "--" + marker], cwd=str(self.workspace / "hyperframes"), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)
                threading.Thread(target=pump_log, args=(process.stdout, log_path), daemon=True).start()
            except OSError as error:
                raise HyperFramesServiceError(f"Could not start HyperFrames {provider} service: {error}", "hyperframes_service_start_failed", 503) from error
            handle = {"process": process, "token": token, "provider": provider, "port": port, "pid": process.pid, "marker": marker, "log": log_path}
            self.services[provider] = handle
            self._save_process_record(provider, {"pid": process.pid, "marker": marker, "executable": node})
            deadline = time.monotonic() + START_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise HyperFramesServiceError(f"HyperFrames {provider} service exited during startup; inspect logs/{log_path.name}", "hyperframes_service_start_failed", 503)
                try:
                    status, _ = _http_json(self._base(provider) + "/health", timeout=2)
                except HyperFramesServiceError:
                    status = 0
                if status == 200:
                    if provider == "gpu" and not self._gpu_probe():
                        self._terminate(handle)
                        raise HyperFramesServiceError("HyperFrames Chromium did not confirm hardware WebGL; remote.gpu is unavailable", "gpu_webgl_unavailable", 503)
                    return handle
                time.sleep(0.25)
            self._terminate(handle)
            raise HyperFramesServiceError(f"HyperFrames {provider} service did not become healthy; inspect logs/{log_path.name}", "hyperframes_service_start_failed", 503)

    def status(self, gpu_status: dict[str, Any] | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {"engine": "hyperframes", "version": self._runtime_version(), "providers": {}, "ffmpeg": _ffmpeg_features()}
        for provider in ("cpu", "gpu"):
            try:
                self._start(provider)
                gpu_probe = self._gpu_probe() if provider == "gpu" else None
                encoder = _select_video_encoder(provider, result["ffmpeg"])
                runtime = self._runtime_report(provider)
                result["providers"][f"remote.{provider}"] = {
                    "status": "ready", "service": "running",
                    "browser_gpu": "hardware" if provider == "gpu" else "software",
                    "browser_renderer": gpu_probe.get("renderer") if gpu_probe else None,
                    "video_encoder": encoder["encoder"], "gpu_encoding": encoder["gpu_encoding"],
                    "runtime": runtime or {"expected_version": self._runtime_version(), "status": "not_reported"},
                }
            except HyperFramesServiceError as error:
                current = self.services.get(provider)
                is_running = bool(current and current["process"].poll() is None)
                result["providers"][f"remote.{provider}"] = {"status": "blocked", "service": "running" if is_running else "stopped", "reason": str(error)}
        result["status"] = "ready" if result["providers"].get("remote.cpu", {}).get("status") == "ready" else "blocked"
        return result

    def render(self, request: dict[str, Any], provider: str, gpu_status: dict[str, Any] | None = None) -> dict[str, Any]:
        if provider not in {"remote.cpu", "remote.gpu"}:
            raise HyperFramesServiceError("provider must be remote.cpu or remote.gpu", "provider_invalid")
        mode = provider.split(".", 1)[1]
        ffmpeg = _ffmpeg_features()
        if not ffmpeg["available"]:
            raise HyperFramesServiceError("The remote HyperFrames service requires FFmpeg and FFprobe on the server.", "ffmpeg_unavailable", 503)
        encoder = _select_video_encoder(mode, ffmpeg, request.get("gpu_encode"))
        handle = self._start(mode)
        gpu_probe = self._gpu_probe() if mode == "gpu" else None
        if mode == "gpu" and not gpu_probe:
            raise HyperFramesServiceError("HyperFrames Chromium has not confirmed hardware WebGL; remote.gpu cannot run.", "gpu_webgl_unavailable", 503)
        projects_root, renders_root = self.roots[mode]
        project, project_hash = _extract_project(request.get("project_zip_b64"), projects_root)
        output_path = renders_root / f"atom-{uuid.uuid4().hex}.mp4"
        started = time.monotonic()
        try:
            entry_file = request.get("entry_file", "index.html")
            if not isinstance(entry_file, str) or not entry_file or Path(entry_file).is_absolute() or ".." in PurePosixPath(entry_file.replace("\\", "/")).parts:
                raise HyperFramesServiceError("entry_file must be a relative path inside the project", "render_input_invalid")
            fps = request.get("fps", 30)
            if not isinstance(fps, int) or isinstance(fps, bool) or not 1 <= fps <= 60:
                raise HyperFramesServiceError("fps must be an integer from 1 to 60", "render_input_invalid")
            quality = request.get("quality", "high")
            if quality not in {"draft", "standard", "high"}:
                raise HyperFramesServiceError("quality must be draft, standard, or high", "render_input_invalid")
            render_ms = request.get("max_render_ms", 15 * 60 * 1000)
            if not isinstance(render_ms, int) or isinstance(render_ms, bool) or not 1000 <= render_ms <= MAX_RENDER_MS:
                raise HyperFramesServiceError("max_render_ms must be between 1 second and 4 hours", "render_input_invalid")
            workers = request.get("workers", 1)
            limit = max(1, min(MAX_RENDER_WORKERS, os.cpu_count() or 1))
            if not isinstance(workers, int) or isinstance(workers, bool) or not 1 <= workers <= limit:
                raise HyperFramesServiceError(f"workers must be an integer from 1 to {limit} (the processors of this node, at most {MAX_RENDER_WORKERS})", "render_input_invalid")
            capture = request.get("capture", "screenshot")
            if capture not in {"screenshot", "fast"}:
                raise HyperFramesServiceError("capture must be screenshot or fast", "render_input_invalid")
            use_gpu_encoder = encoder["gpu_encoding"]
            request_id = str(uuid.uuid4())
            render_status, rendered = _http_json(
                self._base(mode) + "/render", token=handle["token"],
                timeout=(render_ms / 1000) + 60, request_id=request_id,
                body=_producer_render_body(
                    mode, project, output_path, entry_file=entry_file, fps=fps,
                    quality=quality, render_ms=render_ms, gpu_encoding=use_gpu_encoder, workers=workers, capture=capture,
                ),
            )
            if render_status >= 300 or rendered.get("success") is not True:
                raise HyperFramesServiceError(str(rendered.get("error", "HyperFrames render failed"))[:1000], "render_failed", 502)
            expected_size = output_path.stat().st_size
            _validate_output_size(expected_size)
            metadata = _probe_mp4(output_path)
            output_url = rendered.get("outputUrl")
            if not isinstance(output_url, str) or not re.fullmatch(r"/outputs/[A-Za-z0-9-]+", output_url):
                raise HyperFramesServiceError("HyperFrames Producer returned an invalid output reference", "render_output_invalid", 502)
            output_req = urllib.request.Request(self._base(mode) + output_url, headers={"Authorization": "Bearer " + handle["token"]})
            try:
                with urllib.request.urlopen(output_req, timeout=60) as response:
                    output_bytes = response.read(MAX_OUTPUT_BYTES + 1)
            except (urllib.error.URLError, OSError) as error:
                raise HyperFramesServiceError(f"Could not retrieve the HyperFrames output: {error}", "render_output_unavailable", 502) from error
            _validate_output_size(len(output_bytes))
            if len(output_bytes) != expected_size:
                raise HyperFramesServiceError(
                    f"HyperFrames artifact transfer was incomplete: expected {expected_size} bytes, received {len(output_bytes)}.",
                    "render_transfer_incomplete", 502,
                )
            execution = {
                "provider": provider, "host": "atom-server", "platform": "windows",
                "browser_gpu": "hardware" if mode == "gpu" else "software",
                "browser_renderer": gpu_probe.get("renderer") if gpu_probe else "SwiftShader/software",
                "capture_mode_requested": capture if mode == "gpu" else "producer-auto",
                "workers": workers, "cpu_count": os.cpu_count(),
                "video_encoder": encoder["encoder"],
                "gpu_encoding": use_gpu_encoder,
                "render_elapsed_ms": round((time.monotonic() - started) * 1000),
                "hyperframes_version": (self._runtime_report(mode) or {}).get("packages", {}).get("@hyperframes/producer", self._runtime_version()),
                "request_id": request_id,
            }
            return {
                "status": "completed", "skill": "hyperframes.render",
                "artifact": {"name": "video.mp4", "mime_type": "video/mp4", "bytes": len(output_bytes), "data_b64": base64.b64encode(output_bytes).decode("ascii")},
                "execution": execution, "video": metadata,
                "manifest": {"schema": "atom.hyperframes-render/v1", "provider": provider, "project_sha256": project_hash, "output_sha256": hashlib.sha256(output_bytes).hexdigest(), "request_id": rendered.get("requestId")},
            }
        finally:
            output_path.unlink(missing_ok=True)
            shutil.rmtree(project, ignore_errors=True)
            # Producer may have left frame-work files if a render was aborted.
            _clear_directory(renders_root)

    def _terminate(self, handle: dict[str, Any]) -> None:
        process = handle.get("process")
        if not process:
            return
        if process.poll() is not None:
            self._save_process_record(str(handle.get("provider", "")), None)
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=10, check=False)
            else:
                process.terminate()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            try: process.kill(); process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired): return
        self._save_process_record(str(handle.get("provider", "")), None)

    def shutdown(self) -> None:
        with self.lock:
            for handle in self.services.values():
                self._terminate(handle)
            self.services.clear()
            # Remove transient inputs, MP4s, and frame workdirs even when the
            # server is stopped between requests. The installed runtime and
            # operational logs live elsewhere and are intentionally retained.
            for projects, renders in self.roots.values():
                for root in (projects, renders):
                    _clear_directory(root)
                (projects.parent / "runtime-report.json").unlink(missing_ok=True)
