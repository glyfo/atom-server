#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 GLYFO LABS LLC
"""Atom local inference services and network API."""
from __future__ import annotations

import argparse
import base64
import ctypes
from ctypes import wintypes
import hashlib
import hmac
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import tempfile
import uuid
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from server_hyperframes import HyperFramesServiceError, HyperFramesServiceManager, stop_hyperframes_processes
from server_jobs import Job, JobCancelled, JobError, JobResult, JobTable, parse_range
from server_gpu import GpuAdmissionGate, GpuSampler

SERVER_PACKAGE = "atom-server"
SERVER_VERSION = "0.5.0"
API_VERSION = "1"
IMAGE_JOB_SECONDS = 900.0
WATCHDOG_SECONDS = 10.0
MAX_BODY = 32 * 1024 * 1024
MAX_SKILL_BODY = 96 * 1024 * 1024
# 256 MiB MP4s are base64 encoded in the HyperFrames skill response.
MAX_MEDIA_RESPONSE = 384 * 1024 * 1024
MAX_INIT_IMAGE_BYTES = 12 * 1024 * 1024
RUNTIME_TIMEOUT = 30
GPU_SAMPLE_INTERVAL_SECONDS = 0.5
RESPONSE_SOCKET_TIMEOUT_SECONDS = 300
PAIRING_TTL_SECONDS = 600
PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_NVIDIA_INFO_LOCK = threading.Lock()
_NVIDIA_INFO_CACHE: dict[str, Any] = {"checked_at": 0.0, "value": None}
_RUNTIME_HELP_LOCK = threading.Lock()
_RUNTIME_HELP_CACHE: dict[str, str] = {}
DEFAULT_CONFIG = {
    "id": "atom-01", "host": "0.0.0.0", "port": 9077, "default_model": "lfm3-1.7b",
    "runtime": {
        "type": "llama.cpp", "executable": "auto", "endpoint": "http://127.0.0.1:8080", "managed": False,
        "model_profiles": {
            "lfm3-1.7b": {"context_size": 8192, "parallel": 1, "flash_attention": "on", "cache_type_k": "q8_0", "cache_type_v": "q8_0", "mmproj_offload": False},
            "d1-3b": {"context_size": 8192, "parallel": 1, "flash_attention": "on", "cache_type_k": "q8_0", "cache_type_v": "q8_0", "mmproj_offload": True},
            "nuextract-2.0-2b": {"context_size": 8192, "parallel": 1, "flash_attention": "on", "cache_type_k": "q8_0", "cache_type_v": "q8_0", "mmproj_offload": True},
        },
    },
    "image": {"default_profile": "z-image-turbo-q4", "endpoint": "http://127.0.0.1:7861", "profiles": {}},
    "video": {"default_profile": "wan21-t2v-1.3b-q4", "image_to_video_profile": "wan21-vace-1.3b-q4km", "profiles": {}},
    "gpu": {"enabled": True, "max_active_runtimes": 1, "minimum_free_memory_mb": 1280, "image_reserve_memory_mb": 2304, "max_graphics_jobs": 1},
    "graphics": {"runtime": "playwright-1.56.0", "renderer": "WebGL2/ANGLE-D3D11", "max_frames": 48},
    "hyperframes": {"node_executable": "", "version": "0.10.15", "max_archive_bytes": 67108864, "max_output_bytes": 67108864},
    "models": {"agent": "lfm3-1.7b", "code": "lfm3-1.7b", "decision": ["d1-3b"], "extraction": "nuextract-2.0-2b"},
    "deployments": {"runtimes": {}, "models": {}},
}


class AtomError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "invalid_request"):
        super().__init__(message)
        self.status, self.code = status, code


def log_event(event: str, **fields: object) -> None:
    """Write an operational event without exposing credentials or request data."""
    details = " ".join(f"{key}={value}" for key, value in fields.items())
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] {event}" + (f" {details}" if details else ""), flush=True)


def default_workspace() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "Atom"
    return Path(os.environ.get("ATOM_HOME", Path.home() / ".atom"))


def atomic_write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def merge_defaults(value: dict, defaults: dict) -> dict:
    output = defaults.copy()
    for key, item in value.items():
        output[key] = merge_defaults(item, output[key]) if isinstance(item, dict) and isinstance(output.get(key), dict) else item
    return output


def bundled_config() -> dict:
    path = Path(__file__).with_name("atom.json")
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return DEFAULT_CONFIG.copy()


def initialize_workspace(workspace: Path) -> None:
    for name in ("runtimes", "models", "logs"):
        (workspace / name).mkdir(parents=True, exist_ok=True)
    config = workspace / "atom.json"
    if not config.exists():
        atomic_write(config, bundled_config())
    credentials = workspace / "credentials.json"
    if not credentials.exists():
        atomic_write(credentials, {"tokens": {}, "pairing": None, "created_at": int(time.time())})
        if os.name == "nt":
            subprocess.run(["icacls", str(credentials), "/inheritance:r", "/grant:r", f"{os.environ.get('USERNAME', '')}:R"], capture_output=True)
    if not (workspace / "state.json").exists():
        atomic_write(workspace / "state.json", {"server": None, "runtime": None, "models": {}, "jobs": {}})


def load_config(workspace: Path) -> dict:
    initialize_workspace(workspace)
    try:
        defaults = bundled_config()
        config = merge_defaults(json.loads((workspace / "atom.json").read_text(encoding="utf-8")), defaults)
        for kind in ("image", "video"):
            configured = config.get(kind, {})
            profiles = configured.get("profiles", {})
            default_profile = configured.get("default_profile")
            fallback = defaults.get(kind, {}).get("default_profile")
            if default_profile not in profiles and fallback in profiles:
                configured["default_profile"] = fallback
        return config
    except (OSError, json.JSONDecodeError) as error:
        raise AtomError(f"Cannot read atom.json: {error}", 500, "configuration_error") from error


def credentials_path(workspace: Path) -> Path:
    return workspace / "credentials.json"


def secret_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def save_credentials(workspace: Path, credentials: dict) -> None:
    atomic_write(credentials_path(workspace), credentials)


def load_credentials(workspace: Path) -> dict:
    initialize_workspace(workspace)
    try:
        value = json.loads(credentials_path(workspace).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise AtomError(f"Cannot read credentials: {error}", 500, "credentials_error") from error
    if isinstance(value.get("token"), str) and len(value["token"]) >= 24:
        token = value.pop("token")
        value["tokens"] = {"legacy": {"name": "legacy", "token_hash": secret_hash(token), "created_at": value.get("created_at", int(time.time()))}}
        value["pairing"] = None
        save_credentials(workspace, value)
    if not isinstance(value.get("tokens"), dict):
        raise AtomError("Credentials contain no valid client tokens", 500, "credentials_error")
    if "pairing" not in value:
        value["pairing"] = None
        save_credentials(workspace, value)
    return value


def token_is_valid(credentials: dict, token: str) -> bool:
    if len(token) < 24:
        return False
    digest = secret_hash(token)
    return any(hmac.compare_digest(digest, str(item.get("token_hash", ""))) for item in credentials["tokens"].values() if isinstance(item, dict))


def create_pairing(workspace: Path) -> tuple[str, int]:
    credentials = load_credentials(workspace)
    code = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(10))
    expires_at = int(time.time()) + PAIRING_TTL_SECONDS
    credentials["pairing"] = {"code_hash": secret_hash(code), "expires_at": expires_at, "created_at": int(time.time())}
    save_credentials(workspace, credentials)
    return f"{code[:5]}-{code[5:]}", expires_at


def consume_pairing(workspace: Path, code: str, name: str, address: str) -> tuple[str, dict]:
    credentials = load_credentials(workspace)
    pairing = credentials.get("pairing")
    normalized_code = code.replace("-", "").upper()
    if not isinstance(pairing, dict) or not isinstance(pairing.get("expires_at"), int):
        raise AtomError("No active pairing code", 401, "pairing_unavailable")
    if pairing["expires_at"] < int(time.time()):
        credentials["pairing"] = None
        save_credentials(workspace, credentials)
        raise AtomError("Pairing code has expired", 401, "pairing_expired")
    if not hmac.compare_digest(secret_hash(normalized_code), str(pairing.get("code_hash", ""))):
        raise AtomError("Pairing code is invalid", 401, "pairing_invalid")
    client_name = name.strip()
    if not 1 <= len(client_name) <= 64 or any(char.isspace() and char in "\r\n" for char in client_name):
        raise AtomError("Client name must contain 1 to 64 characters")
    token = secrets.token_urlsafe(32)
    client_id = "client-" + uuid.uuid4().hex[:12]
    client = {"id": client_id, "name": client_name, "token_hash": secret_hash(token), "created_at": int(time.time()), "address": address}
    credentials["tokens"][client_id] = client
    credentials["pairing"] = None
    save_credentials(workspace, credentials)
    return token, {key: value for key, value in client.items() if key != "token_hash"}


def revoke_client(workspace: Path, identifier: str) -> dict:
    credentials = load_credentials(workspace)
    matches = [(client_id, client) for client_id, client in credentials["tokens"].items() if client_id == identifier or client.get("name") == identifier]
    if not matches:
        raise AtomError("Client was not found", 404, "client_not_found")
    if len(matches) > 1:
        raise AtomError("More than one client uses that name. Use its client ID.", 409, "client_ambiguous")
    client_id, client = matches[0]
    del credentials["tokens"][client_id]
    save_credentials(workspace, credentials)
    return {key: value for key, value in client.items() if key != "token_hash"}


def load_state(workspace: Path) -> dict:
    initialize_workspace(workspace)
    try:
        return json.loads((workspace / "state.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"server": None, "runtime": None, "models": {}, "jobs": {}}


def save_state(workspace: Path, state: dict) -> None:
    atomic_write(workspace / "state.json", state)


def run_command(command: list[str], timeout: int = 5) -> tuple[int, str]:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
        return result.returncode, (result.stdout or result.stderr).strip()
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def runtime_help_text(executable: str) -> str:
    key = str(Path(executable).resolve()).casefold()
    with _RUNTIME_HELP_LOCK:
        if key in _RUNTIME_HELP_CACHE:
            return _RUNTIME_HELP_CACHE[key]
        _, output = run_command([executable, "--help"], timeout=15)
        _RUNTIME_HELP_CACHE[key] = output.casefold()
        return _RUNTIME_HELP_CACHE[key]


def supports_runtime_option(help_text: str, option: str) -> bool:
    return bool(re.search(re.escape(option.casefold()) + r"(?=$|[\s,=])", help_text))


def llama_tuning_args(model_profile: dict[str, Any], help_text: str, gpu_enabled: bool, fit_target_mb: int) -> tuple[list[str], dict[str, Any]]:
    args: list[str] = []
    tuning: dict[str, Any] = {"requested": dict(model_profile), "applied": {}, "unsupported": []}
    for option, key in (
        ("--ctx-size", "context_size"), ("--parallel", "parallel"),
        ("--flash-attn", "flash_attention"), ("--cache-type-k", "cache_type_k"),
        ("--cache-type-v", "cache_type_v"),
    ):
        value = model_profile.get(key)
        if value is None:
            continue
        if supports_runtime_option(help_text, option):
            args.extend([option, str(value)])
            tuning["applied"][key] = value
        else:
            tuning["unsupported"].append(key)
    if model_profile.get("mmproj_offload") is False:
        if supports_runtime_option(help_text, "--no-mmproj-offload"):
            args.append("--no-mmproj-offload")
            tuning["applied"]["mmproj_offload"] = False
        else:
            tuning["unsupported"].append("mmproj_offload")
    if gpu_enabled:
        fit_available = supports_runtime_option(help_text, "--fit")
        fit_target_available = supports_runtime_option(help_text, "--fit-target")
        if fit_available and fit_target_available:
            args.extend(["--fit", "on"])
            args.extend(["--fit-target", str(fit_target_mb)])
            tuning["applied"]["fit_target_mb"] = fit_target_mb
        elif supports_runtime_option(help_text, "--n-gpu-layers"):
            # Prefer CPU inference to taking unbudgeted memory from image work.
            args.extend(["--n-gpu-layers", "0"])
            tuning["applied"]["gpu_layers"] = 0
            if fit_available and not fit_target_available:
                tuning["unsupported"].append("fit_target_mb")
        else:
            raise AtomError("Pinned llama.cpp binary exposes no verified GPU placement control", 503, "runtime_gpu_config_unsupported")
    else:
        if supports_runtime_option(help_text, "--n-gpu-layers"):
            args.extend(["--n-gpu-layers", "0"])
        if supports_runtime_option(help_text, "--fit"):
            args.extend(["--fit", "off"])
    if supports_runtime_option(help_text, "-lv"):
        args.extend(["-lv", "4"])
        tuning["applied"]["log_verbosity"] = 4
    elif supports_runtime_option(help_text, "--verbosity"):
        args.extend(["--verbosity", "4"])
        tuning["applied"]["log_verbosity"] = 4
    else:
        tuning["unsupported"].append("log_verbosity")
    return args, tuning


def nvidia_info() -> dict:
    now = time.monotonic()
    with _NVIDIA_INFO_LOCK:
        cached = _NVIDIA_INFO_CACHE.get("value")
        if isinstance(cached, dict) and now - float(_NVIDIA_INFO_CACHE.get("checked_at", 0.0)) < GPU_SAMPLE_INTERVAL_SECONDS:
            return {**cached, "processes": [dict(item) for item in cached.get("processes", [])]}
        code, output = run_command(["nvidia-smi", "--query-gpu=name,memory.total,memory.free,driver_version,utilization.gpu,memory.used", "--format=csv,noheader,nounits"])
        if code or not output:
            result = {"available": False, "name": None, "memory_total_mb": None, "memory_free_mb": None, "driver_version": None, "utilization_gpu_percent": None, "memory_used_mb": None, "process_query_supported": False, "processes": []}
        else:
            fields = [item.strip() for item in output.splitlines()[0].split(",")]
            try:
                result = {"available": True, "name": fields[0], "memory_total_mb": int(fields[1]), "memory_free_mb": int(fields[2]), "driver_version": fields[3], "utilization_gpu_percent": int(fields[4]) if len(fields) > 4 and fields[4].isdigit() else None, "memory_used_mb": int(fields[5]) if len(fields) > 5 and fields[5].isdigit() else None, "process_query_supported": False, "processes": []}
                process_code, process_output = run_command(["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits"], timeout=2)
                if not process_code:
                    result["process_query_supported"] = True
                    for line in process_output.splitlines():
                        pieces = [item.strip() for item in line.split(",", 2)]
                        if len(pieces) != 3:
                            continue
                        try:
                            pid = int(pieces[0])
                        except ValueError:
                            continue
                        try:
                            memory_mb = int(pieces[2])
                        except ValueError:
                            memory_mb = None
                        result["processes"].append({"pid": pid, "name": pieces[1], "memory_used_mb": memory_mb})
            except (IndexError, ValueError):
                result = {"available": False, "name": None, "memory_total_mb": None, "memory_free_mb": None, "driver_version": None, "utilization_gpu_percent": None, "memory_used_mb": None, "process_query_supported": False, "processes": []}
        _NVIDIA_INFO_CACHE["checked_at"] = now
        _NVIDIA_INFO_CACHE["value"] = result
        return {**result, "processes": [dict(item) for item in result.get("processes", [])]}


def attribute_gpu_processes(workspace: Path, gpu: dict[str, Any]) -> dict[str, Any]:
    """Attach Atom ownership to GPU PIDs without guessing about unrelated use."""
    if not gpu.get("process_query_supported"):
        return {**gpu, "processes": [], "process_attribution": "unavailable"}
    state = load_state(workspace)
    owners: dict[int, dict[str, Any]] = {}
    for key, owner in (("runtime_process", "llama.cpp"), ("image_process", "stable-diffusion.cpp")):
        record = state.get(key)
        if isinstance(record, dict) and isinstance(record.get("pid"), int):
            owners[record["pid"]] = {"atom_service": owner, "model": record.get("model") or record.get("profile")}
    try:
        records = json.loads((workspace / "hyperframes-processes.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        records = {}
    if isinstance(records, dict):
        for provider, record in records.items():
            if isinstance(record, dict) and isinstance(record.get("pid"), int):
                owners[record["pid"]] = {"atom_service": "hyperframes", "provider": provider}
    processes = []
    for item in gpu.get("processes", []):
        process = dict(item)
        owner = owners.get(process.get("pid"))
        process["atom"] = owner if owner else None
        processes.append(process)
    attribution = "pid_match" if processes else "no_compute_processes_reported"
    return {**gpu, "processes": processes, "process_attribution": attribution}


def summarize_gpu_samples(samples: list[dict[str, Any]]) -> dict[str, Any]:
    if not samples:
        return {"available": False, "samples": 0}
    process_peaks: dict[int, dict[str, Any]] = {}
    for sample in samples:
        for process in sample.get("processes", []):
            pid = process.get("pid")
            used_mb = process.get("memory_used_mb")
            if not isinstance(pid, int) or not isinstance(used_mb, int):
                continue
            record = process_peaks.setdefault(pid, {
                "pid": pid, "name": process.get("name"), "atom": process.get("atom"),
                "peak_memory_used_mb": used_mb,
            })
            record["peak_memory_used_mb"] = max(record["peak_memory_used_mb"], used_mb)
            if process.get("atom") is not None:
                record["atom"] = process["atom"]
    return {
        "available": True,
        "name": samples[-1].get("name"),
        "samples": len(samples),
        "peak_utilization_gpu_percent": max((item.get("utilization_gpu_percent") or 0) for item in samples),
        "peak_memory_used_mb": max((item.get("memory_used_mb") or 0) for item in samples),
        "min_memory_free_mb": min((item.get("memory_free_mb") or 0) for item in samples),
        "driver_version": samples[-1].get("driver_version"),
        "process_attribution": samples[-1].get("process_attribution", "not_sampled"),
        "processes": sorted(process_peaks.values(), key=lambda item: item["pid"]),
    }


def capture_gpu_sample(workspace: Path) -> dict[str, Any]:
    return attribute_gpu_processes(workspace, nvidia_info())


def find_llama_server(config: dict, workspace: Path) -> str | None:
    candidate = config["runtime"].get("executable", "auto")
    if candidate != "auto" and Path(candidate).is_file():
        return str(Path(candidate))
    runtime_definition = config.get("deployments", {}).get("runtimes", {}).get("llama.cpp", {})
    version = runtime_definition.get("version") if isinstance(runtime_definition, dict) else None
    if isinstance(version, str):
        pinned = workspace / "runtimes" / version
        for executable in pinned.rglob("llama-server.exe") if pinned.exists() else ():
            return str(executable)
        for executable in pinned.rglob("llama-server") if pinned.exists() else ():
            return str(executable)
    registered = load_state(workspace).get("runtime", {}) or {}
    path = registered.get("executable")
    if path and Path(path).is_file() and (not version or registered.get("version") == version):
        return path
    return None


def runtime_request(config: dict, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    endpoint = config["runtime"]["endpoint"].rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(endpoint, data=data, method=method, headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=300 if path in ("/v1/chat/completions", "/v1/systemone") else RUNTIME_TIMEOUT) as response:
            body = response.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                raise AtomError("Runtime response exceeds limit", 502, "runtime_response_too_large")
            return response.status, json.loads(body or b"{}")
    except urllib.error.HTTPError as error:
        try:
            details = json.loads(error.read(MAX_BODY))
        except (json.JSONDecodeError, OSError):
            details = {"error": {"message": str(error)}}
        return error.code, details
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise AtomError(f"llama-server is unavailable: {error}", 503, "runtime_unavailable") from error


def runtime_probe(config: dict) -> dict[str, Any]:
    endpoint = urllib.parse.urlparse(str(config["runtime"]["endpoint"]))
    host = endpoint.hostname or "127.0.0.1"
    port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    result: dict[str, Any] = {"endpoint": f"{host}:{port}", "port_open": False, "health": False, "models": False, "model_ids": [], "error": None}
    try:
        with socket.create_connection((host, port), timeout=2):
            result["port_open"] = True
    except OSError as error:
        result["error"] = str(error)
        return result
    try:
        status, _ = runtime_request(config, "GET", "/health")
        result["health"] = 200 <= status < 300
    except (AtomError, OSError) as error:
        result["error"] = str(error)
    try:
        status, body = runtime_request(config, "GET", "/v1/models")
        result["models"] = 200 <= status < 500
        if result["models"]:
            result["model_ids"] = [str(item.get("id")) for item in body.get("data", []) if isinstance(item, dict) and isinstance(item.get("id"), str)]
    except (AtomError, OSError) as error:
        result["error"] = str(error)
    return result


def runtime_connected(config: dict) -> bool:
    """The model API is the readiness check used for inference requests."""
    return bool(runtime_probe(config)["models"])


def runtime_ready_for_model(probe: dict[str, Any], model: str) -> bool:
    return bool(probe.get("port_open") and probe.get("health") and model in probe.get("model_ids", []))


def image_request(config: dict, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    endpoint = str(config["image"]["endpoint"]).rstrip("/") + path
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(endpoint, data=data, method=method, headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=7200) as response:
            raw = response.read(MAX_MEDIA_RESPONSE + 1)
            if len(raw) > MAX_MEDIA_RESPONSE:
                raise AtomError("stable-diffusion.cpp response exceeds the media limit", 502, "media_response_too_large")
            return response.status, json.loads(raw or b"{}")
    except urllib.error.HTTPError as error:
        try: return error.code, json.loads(error.read(1024 * 1024) or b"{}")
        except (json.JSONDecodeError, OSError): return error.code, {"error": str(error)}
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise AtomError(f"stable-diffusion.cpp is unavailable: {error}", 503, "image_runtime_unavailable") from error


def refresh_image_model_catalog(config: dict) -> None:
    """Make newly provisioned image/video components visible to sdcpp."""
    status, response = image_request(config, "POST", "/sdcpp/v1/models/refresh", {})
    if status < 200 or status >= 300:
        raise AtomError(
            f"stable-diffusion.cpp could not refresh its model catalog: {response}",
            502,
            "image_catalog_refresh_failed",
        )
    errors = response.get("errors", []) if isinstance(response, dict) else []
    if errors:
        raise AtomError(
            f"stable-diffusion.cpp found errors while refreshing its model catalog: {errors}",
            502,
            "image_catalog_refresh_failed",
        )
    log_event("stable-diffusion model catalog refreshed")


def image_probe(config: dict) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(str(config["image"]["endpoint"]))
    host, port = parsed.hostname or "127.0.0.1", parsed.port or 80
    result = {"endpoint": f"{host}:{port}", "port_open": False, "model_api": False, "models": [], "error": None}
    try:
        with socket.create_connection((host, port), timeout=2): result["port_open"] = True
        status, body = image_request(config, "GET", "/v1/models")
        result["model_api"] = 200 <= status < 300
        result["models"] = [str(item.get("id")) for item in body.get("data", []) if isinstance(item, dict) and item.get("id")]
    except (AtomError, OSError) as error:
        result["error"] = str(error)
    return result


def image_model_catalog_paths(config: dict) -> set[str] | None:
    """Return the model files indexed by stable-diffusion.cpp, if available."""
    status, response = image_request(config, "GET", "/sdcpp/v1/model-files")
    if not 200 <= status < 300 or not isinstance(response, dict) or not isinstance(response.get("files"), list):
        return None
    paths = set()
    for item in response["files"]:
        if not isinstance(item, dict):
            continue
        relative = item.get("relative_path", item.get("id"))
        if isinstance(relative, str):
            paths.add(relative.replace("\\", "/").lstrip("/"))
    return paths


def video_profile_catalogued(config: dict, profile_id: str, catalog_paths: set[str] | None) -> bool:
    if catalog_paths is None:
        return False
    profile = config.get("video", {}).get("profiles", {}).get(profile_id)
    components = profile.get("components") if isinstance(profile, dict) else None
    if not isinstance(components, dict) or not components:
        return False
    for definition in components.values():
        destination = definition.get("destination") if isinstance(definition, dict) else None
        if not isinstance(destination, str):
            return False
        relative = Path(destination).as_posix()
        if relative.startswith("models/"):
            relative = relative[len("models/"):]
        if relative not in catalog_paths:
            return False
    return True


def start_image_runtime(workspace: Path, config: dict, components: dict[str, Path]) -> dict:
    probe = image_probe(config)
    state = load_state(workspace)
    active = state.get("image_process") if isinstance(state.get("image_process"), dict) else None
    desired_profile = config["image"]["default_profile"]
    if probe["model_api"] and probe["models"] and active and active.get("profile") == desired_profile:
        return {"reused": True, "probe": probe}
    if probe["model_api"] and probe["models"] and active and active.get("profile") != desired_profile:
        pid = active.get("pid")
        expected = (state.get("image_runtime") or {}).get("executable")
        if not isinstance(pid, int) or not is_owned_process(active, pid, expected):
            raise AtomError("An image server with a different model profile is already running and Atom cannot safely replace it", 409, "image_profile_busy")
        if os.name == "nt": subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        else: os.kill(pid, signal.SIGTERM)
        state["image_process"] = None; save_state(workspace, state)
    elif probe["model_api"] and probe["models"] and not active:
        raise AtomError("An unmanaged image server is already using the image endpoint; Atom cannot confirm which profile it loaded", 409, "image_profile_busy")
    runtime = state.get("image_runtime") or {}
    executable = runtime.get("executable")
    if not executable or not Path(executable).is_file():
        raise AtomError("sd-server.exe is not installed", 503, "image_runtime_unavailable")
    endpoint = urllib.parse.urlparse(config["image"]["endpoint"])
    help_text = runtime_help_text(executable)
    command = [executable, "--diffusion-model", str(components["diffusion_model"]), "--vae", str(components["vae"]), "--listen-ip", "127.0.0.1", "--listen-port", str(endpoint.port or 7861), "--cfg-scale", "1.0", "--steps", "4", "--clip-on-cpu", "--flash-attn", "off,diffusion=on"]
    command.append("--offload-to-cpu")
    live_vram_supported = supports_runtime_option(help_text, "--max-vram")
    vae_tiling_supported = supports_runtime_option(help_text, "--vae-tiling")
    if live_vram_supported:
        command.extend(["--max-vram", "0"])
    if vae_tiling_supported:
        command.append("--vae-tiling")
    if "clip_l" in components: command.extend(["--clip_l", str(components["clip_l"])])
    if "t5xxl" in components: command.extend(["--t5xxl", str(components["t5xxl"])])
    if "llm" in components: command.extend(["--llm", str(components["llm"])])
    log_event("starting stable-diffusion.cpp", profile=desired_profile, memory_policy="live-VRAM, VAE tiling, and CPU weight offload" if live_vram_supported and vae_tiling_supported else "CPU weight offload with supported memory controls", live_vram_option=live_vram_supported, vae_tiling_available=vae_tiling_supported, vae_tiling_enabled=vae_tiling_supported, image_reserve_mb=int(config.get("gpu", {}).get("image_reserve_memory_mb", 2304)))
    log_path = workspace / "logs" / "stable-diffusion.log"; log_path.parent.mkdir(exist_ok=True)
    with log_path.open("ab") as log:
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0) if os.name == "nt" else 0
        process = subprocess.Popen(command, cwd=str(workspace), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)
    service_started = time.monotonic()
    state["image_process"] = {"pid": process.pid, "marker": Path(executable).name, "executable": str(Path(executable).resolve()), "profile": desired_profile, "log": "logs/stable-diffusion.log", "started_at": int(time.time()), "live_vram_option": live_vram_supported, "vae_tiling_available": vae_tiling_supported}; save_state(workspace, state)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        probe = image_probe(config)
        if probe["model_api"] and probe["models"]:
            state = load_state(workspace)
            state["image_process"]["startup_elapsed_ms"] = round((time.monotonic() - service_started) * 1000)
            save_state(workspace, state)
            log_event("stable-diffusion.cpp ready", profile=desired_profile, pid=process.pid, startup_elapsed_ms=state["image_process"]["startup_elapsed_ms"], live_vram_option=live_vram_supported)
            return {**state["image_process"], "probe": probe}
        if process.poll() is not None: break
        time.sleep(1)
    raise AtomError("stable-diffusion.cpp did not load the image profile. See logs/stable-diffusion.log.", 503, "image_runtime_unavailable")


def discover_system(config: dict, workspace: Path) -> dict:
    usage = shutil.disk_usage(workspace)
    gpu = attribute_gpu_processes(workspace, nvidia_info())
    llama = find_llama_server(config, workspace)
    return {
        "id": config["id"], "package": SERVER_PACKAGE, "version": SERVER_VERSION, "platform": "windows" if os.name == "nt" else sys.platform,
        "windows_version": platform.version() if os.name == "nt" else None,
        "python_version": platform.python_version(), "cpu": platform.processor() or platform.machine(),
        "ram_mb": _ram_mb(), "disk_free_mb": usage.free // 1024 // 1024, "gpu": gpu,
        "software": {"python": {"available": sys.version_info >= (3, 10)}, "llama-server": {"available": bool(llama), "path": llama, "acceleration": llama_acceleration_status(config, workspace)}, "runtime": {"connected": runtime_connected(config)}},
    }


def llama_acceleration_status(config: dict, workspace: Path) -> dict[str, Any]:
    """Report CUDA only when the current llama-server log proves layer offload."""
    requested = bool(config.get("gpu", {}).get("enabled"))
    state = load_state(workspace)
    process = state.get("runtime_process") if isinstance(state.get("runtime_process"), dict) else {}
    log_path = workspace / "logs" / "llama-server.log"
    log_text = ""
    try:
        with log_path.open("rb") as source:
            offset = process.get("log_offset")
            if isinstance(offset, int) and offset >= 0:
                source.seek(offset)
                log_text = source.read(8 * 1024 * 1024).decode("utf-8", errors="replace")
            else:
                # Legacy process records have no byte offset. Use only the latest
                # startup block instead of mistaking an older run for evidence.
                log_text = source.read()[-8 * 1024 * 1024:].decode("utf-8", errors="replace")
                starts = [match.start() for match in re.finditer(r"llama[_ ]server: initializing", log_text, re.IGNORECASE)]
                if starts:
                    log_text = log_text[starts[-1]:]
    except OSError:
        pass
    offload = re.findall(r"offloaded\s+(\d+)\s*/\s*(\d+)\s+layers?\s+to\s+(?:GPU|CUDA\d*)", log_text, re.IGNORECASE)
    device_match = re.search(r"Device\s+\d+\s*:\s*(NVIDIA[^,\r\n]+)", log_text, re.IGNORECASE)
    cuda_seen = bool(re.search(r"ggml_cuda_init|CUDA\d*\s+model buffer|CUDA\s+devices?", log_text, re.IGNORECASE)) or bool(device_match)
    if not requested:
        status, reason = "cpu", "GPU inference is disabled in the server configuration."
    elif offload and int(offload[-1][0]) > 0 and cuda_seen:
        status, reason = "gpu", None
    elif offload and int(offload[-1][0]) == 0:
        status, reason = "cpu", "llama.cpp reports no layers offloaded to CUDA."
    elif offload:
        status, reason = "unknown", "llama.cpp reported layer placement, but its CUDA initialization was not visible in the active log."
    else:
        status, reason = "unknown", "The active llama-server log has no layer-offload result yet."
    return {
        "status": status,
        "requested": requested,
        "device": (device_match.group(1).strip() if device_match else "NVIDIA CUDA") if status == "gpu" else None,
        "offloaded_layers": f"{offload[-1][0]}/{offload[-1][1]}" if offload else None,
        "fit_target_mb": process.get("fit_target_mb"),
        "startup_elapsed_ms": process.get("startup_elapsed_ms"),
        "tuning": process.get("tuning"),
        "reason": reason,
    }


def _ram_mb() -> int | None:
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        status = MemoryStatus(); status.dwLength = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.ullTotalPhys // 1024 // 1024
    return None


def verify_checksum(path: Path, expected: str) -> bool:
    if len(expected) != 64 or any(char not in "0123456789abcdef" for char in expected.lower()):
        return False
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return hmac.compare_digest(digest.hexdigest(), expected.lower())


def safe_extract_zip(archive: Path, destination: Path) -> bool:
    destination = destination.resolve()
    try:
        with zipfile.ZipFile(archive) as bundle:
            for member in bundle.infolist():
                target = (destination / member.filename).resolve()
                if target != destination and destination not in target.parents:
                    return False
            bundle.extractall(destination)
    except (OSError, zipfile.BadZipFile):
        return False
    return True


def valid_model_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 4 and path.open("rb").read(4) == b"GGUF"
    except OSError:
        return False


class DeploymentManager:
    def __init__(self, workspace: Path, config: dict):
        self.workspace, self.config, self.lock = workspace, config, threading.Lock()

    def start(self, kind: str, target: str) -> dict:
        if kind not in ("runtime", "model"):
            raise AtomError("type must be runtime or model")
        group = "runtimes" if kind == "runtime" else "models"
        definition = self.config.get("deployments", {}).get(group, {}).get(target)
        if not isinstance(definition, dict):
            raise AtomError("Deployment target is not approved", 400, "unknown_deployment")
        with self.lock:
            state = load_state(self.workspace)
            if any(job.get("status") in ("pending", "running") for job in state.get("jobs", {}).values()):
                raise AtomError("Another deployment is active", 409, "deployment_busy")
            job_id = "deploy-" + uuid.uuid4().hex[:12]
            state.setdefault("jobs", {})[job_id] = {"id": job_id, "type": kind, "target": target, "status": "pending", "created_at": int(time.time())}
            save_state(self.workspace, state)
            threading.Thread(target=self._run, args=(job_id, kind, target, definition), daemon=True).start()
            return state["jobs"][job_id]

    def _update(self, job_id: str, **changes: Any) -> None:
        state = load_state(self.workspace); state["jobs"][job_id].update(changes); save_state(self.workspace, state)

    def _run(self, job_id: str, kind: str, target: str, definition: dict) -> None:
        self._update(job_id, status="running", started_at=int(time.time()))
        log_event("deployment started", type=kind, target=target)
        try:
            if kind == "runtime":
                found = find_llama_server(self.config, self.workspace)
                if found:
                    self._install_runtime_companions(definition, Path(found))
                    state = load_state(self.workspace); state["runtime"] = {"executable": found, "managed": bool(definition.get("version")), "version": definition.get("version")}; save_state(self.workspace, state)
                else:
                    self._download_runtime(definition)
            else:
                self._download_model(target, definition)
            self._update(job_id, status="completed", completed_at=int(time.time()))
            log_event("deployment completed", type=kind, target=target)
        except Exception as error:
            self._update(job_id, status="failed", completed_at=int(time.time()), error=str(error))
            log_event("deployment failed", type=kind, target=target, reason=str(error))

    def _download(self, definition: dict, target: Path) -> Path:
        url, expected = definition.get("url"), definition.get("sha256")
        if not isinstance(url, str) or not url.startswith("https://") or not isinstance(expected, str):
            raise AtomError("Deployment lacks a verified HTTPS artifact", 500, "deployment_registry_error")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".part")
        try:
            with urllib.request.urlopen(url, timeout=300) as source, temporary.open("wb") as output:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk: break
                    output.write(chunk)
            if not verify_checksum(temporary, expected):
                raise AtomError("Artifact checksum does not match", 502, "checksum_mismatch")
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return target

    def _download_model(self, target: str, definition: dict) -> None:
        destination = (self.workspace / definition["destination"]).resolve()
        models = (self.workspace / "models").resolve()
        if models not in destination.parents:
            raise AtomError("Model destination is outside workspace", 500, "deployment_registry_error")
        if destination.exists() and verify_checksum(destination, definition["sha256"]):
            pass
        else:
            required = int(definition.get("size", 0)) + 128 * 1024 * 1024
            if shutil.disk_usage(models).free < required:
                raise AtomError(f"Not enough free storage for {target}; required: {required // (1024 * 1024)} MB including temporary download space", 507, "insufficient_storage")
            self._download(definition, destination)
        if definition.get("validation") == "gguf" and not valid_model_file(destination):
            raise AtomError("Downloaded model failed GGUF validation", 502, "artifact_invalid")
        state = load_state(self.workspace); state.setdefault("models", {})[target] = {"path": str(destination), "version": definition["version"], "managed": True}; save_state(self.workspace, state)

    def _download_runtime(self, definition: dict) -> None:
        destination = self.workspace / definition.get("destination", "runtimes/runtime.zip")
        archive = destination if destination.is_file() and verify_checksum(destination, definition["sha256"]) else self._download(definition, destination)
        runtime_dir = self.workspace / "runtimes" / definition.get("version", "runtime")
        if not safe_extract_zip(archive, runtime_dir):
            raise AtomError("Runtime archive contains an unsafe path", 502, "unsafe_archive")
        executable = next(runtime_dir.rglob("llama-server.exe"), None)
        if executable is None:
            raise AtomError("Runtime archive contains no llama-server.exe", 502, "artifact_invalid")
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
                    raise AtomError("Not enough free storage for the llama.cpp CUDA runtime", 507, "insufficient_storage")
                archive_path = self.workspace / companion["destination"]
                if archive_path.is_file() and verify_checksum(archive_path, companion["sha256"]):
                    archive = archive_path
                else:
                    log_event("installing runtime companion", target="llama.cpp", size_mb=size // (1024 * 1024))
                    archive = self._download(companion, archive_path)
                if not safe_extract_zip(archive, executable.parent):
                    raise AtomError("llama.cpp CUDA archive contains an unsafe path", 502, "unsafe_archive")
            missing = [path.name for path in required if not path.is_file() or path.stat().st_size <= 0]
            if missing:
                raise AtomError(f"llama.cpp CUDA runtime is missing: {', '.join(missing)}", 502, "artifact_invalid")
            log_event("runtime companion ready", target="llama.cpp", files=len(required))
        state = load_state(self.workspace); state["runtime"] = {"executable": str(executable), "managed": True, "version": definition.get("version")}; save_state(self.workspace, state)

    def deploy_image_stack(self) -> dict[str, Path]:
        image = self.config.get("image", {})
        profile_id = str(image.get("default_profile", ""))
        profile = image.get("profiles", {}).get(profile_id)
        if not isinstance(profile, dict):
            raise AtomError("Configured image profile is not registered", 500, "image_registry_error")
        runtime = self.config["deployments"]["runtimes"].get("stable-diffusion.cpp")
        if not isinstance(runtime, dict):
            raise AtomError("stable-diffusion.cpp runtime is not registered", 500, "image_registry_error")
        self._download_image_runtime(runtime)
        log_event("provisioning image profile", profile=profile_id)
        found = {}
        for slot, definition in profile.get("components", {}).items():
            destination = (self.workspace / definition["destination"]).resolve()
            if (self.workspace / "models").resolve() not in destination.parents:
                raise AtomError("Image artifact destination is outside models", 500, "image_registry_error")
            if not destination.is_file() or not verify_checksum(destination, definition["sha256"]):
                if shutil.disk_usage(destination.parent if destination.parent.exists() else self.workspace).free < definition.get("size", 0) + 1024**3:
                    raise AtomError("Not enough free disk space for image profile", 507, "insufficient_storage")
                try:
                    self._download(definition, destination)
                except (OSError, urllib.error.URLError) as error:
                    raise AtomError(f"Could not download image component {slot}: {error}", 502, "download_failed") from error
            if definition.get("size") and destination.stat().st_size != definition["size"]:
                raise AtomError(f"Image component size mismatch: {slot}", 502, "artifact_invalid")
            if definition.get("validation") == "gguf" and not valid_model_file(destination):
                raise AtomError(f"Image component is not valid GGUF: {slot}", 502, "artifact_invalid")
            found[slot] = destination
            log_event("image component ready", component=slot, path=destination.name)
        expected = {"diffusion_model", "clip_l", "t5xxl", "vae"} if profile.get("engine") == "flux" else {"diffusion_model", "llm", "vae"}
        if set(found) != expected:
            raise AtomError(f"Image profile components must be: {', '.join(sorted(expected))}", 500, "image_registry_error")
        return found

    def deploy_video_stack(self) -> dict[str, Path]:
        video = self.config.get("video", {})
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
        state = load_state(self.workspace)
        state["video_profiles"] = {key: {"id": key, "components": value, "ready": True} for key, value in found.items()}
        state["video_profile"] = state["video_profiles"].get(default_profile)
        save_state(self.workspace, state)
        return profiles.get(default_profile, {})

    def deploy_video_profile(self, profile_id: str) -> dict[str, Path]:
        profile = self.config.get("video", {}).get("profiles", {}).get(profile_id)
        if not isinstance(profile, dict):
            raise AtomError(f"Configured video profile is not registered: {profile_id}", 500, "video_registry_error")
        found = {}
        log_event("provisioning video profile", profile=profile_id, mode=profile.get("mode"))
        for slot, definition in profile.get("components", {}).items():
            destination = (self.workspace / definition["destination"]).resolve()
            if (self.workspace / "models").resolve() not in destination.parents:
                raise AtomError("Video artifact destination is outside models", 500, "video_registry_error")
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.is_file() or not verify_checksum(destination, definition["sha256"]):
                log_event("downloading video component", component=slot, size_mb=definition.get("size", 0) // (1024 * 1024))
                required = int(definition.get("size", 0)) + 128 * 1024 * 1024
                if shutil.disk_usage(destination.parent).free < required:
                    raise AtomError(f"Not enough free storage for video component {slot}; required: {required // (1024 * 1024)} MB including temporary download space", 507, "insufficient_storage")
                try:
                    self._download(definition, destination)
                except (OSError, urllib.error.URLError) as error:
                    raise AtomError(f"Could not download video component {slot}: {error}", 502, "download_failed") from error
            if definition.get("size") and destination.stat().st_size != definition["size"]:
                raise AtomError(f"Video component size mismatch: {slot}", 502, "artifact_invalid")
            if definition.get("validation") == "gguf" and not valid_model_file(destination):
                raise AtomError(f"Video component is not valid GGUF: {slot}", 502, "artifact_invalid")
            found[slot] = destination
            log_event("video component verified", component=slot, path=destination.name)
        if set(found) != {"diffusion_model", "t5xxl", "vae"}:
            raise AtomError("Wan video profile requires diffusion_model, t5xxl, and vae", 500, "video_registry_error")
        return found

    def _download_image_runtime(self, definition: dict) -> Path:
        runtime_dir = self.workspace / "runtimes" / definition["version"]
        executable = next(runtime_dir.rglob("sd-server.exe"), None) if runtime_dir.exists() else None
        if not executable:
            archive = self._download(definition, self.workspace / definition["destination"])
            if not safe_extract_zip(archive, runtime_dir):
                raise AtomError("stable-diffusion.cpp archive contains an unsafe path", 502, "unsafe_archive")
            executable = next(runtime_dir.rglob("sd-server.exe"), None)
        if not executable:
            raise AtomError("Runtime archive contains no sd-server.exe", 502, "artifact_invalid")
        for companion in definition.get("companions", []):
            required = [runtime_dir / name for name in companion.get("required_files", [])]
            if not all(path.is_file() for path in required):
                archive = self._download(companion, self.workspace / companion["destination"])
                if not safe_extract_zip(archive, runtime_dir):
                    raise AtomError("stable-diffusion.cpp CUDA archive contains an unsafe path", 502, "unsafe_archive")
            missing = [path.name for path in required if not path.is_file()]
            if missing:
                raise AtomError(f"stable-diffusion.cpp CUDA runtime is missing: {', '.join(missing)}", 502, "artifact_invalid")
        state = load_state(self.workspace); state["image_runtime"] = {"executable": str(executable), "version": definition["version"]}; save_state(self.workspace, state)
        return executable


def wait_for_deployment(workspace: Path, job_id: str) -> dict:
    while True:
        job = load_state(workspace).get("jobs", {}).get(job_id)
        if not isinstance(job, dict):
            raise AtomError("Deployment job was lost", 500, "deployment_error")
        if job.get("status") == "completed":
            return job
        if job.get("status") == "failed":
            raise AtomError(str(job.get("error", "Deployment failed")), 502, "deployment_error")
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
        log_event("checking model component", model=target)
        job = manager.start("model", target)
        wait_for_deployment(workspace, str(job["id"]))


def prepare_services(workspace: Path) -> None:
    """Provision local services from a detached worker and persist its result."""
    config = load_config(workspace)
    state = load_state(workspace)
    bootstrap = state.get("bootstrap") if isinstance(state.get("bootstrap"), dict) else {}
    bootstrap_started = time.monotonic()
    state["bootstrap"] = {**bootstrap, "status": "running", "started_at": int(time.time()), "log": "logs/bootstrap.log"}
    save_state(workspace, state)
    try:
        log_event("preparing text runtime and model")
        prepare_default_runtime(workspace, config, start=False)
        log_event("preparing all decision and extraction models")
        prepare_catalog_models(workspace, config)
        profile = DeploymentManager(workspace, config).deploy_image_stack()
        start_image_runtime(workspace, config, profile)
        # Fit llama.cpp after stable-diffusion.cpp has established its actual
        # device allocation, so fit-target remains free for upcoming images.
        start_managed_runtime(workspace, config, str(config["default_model"]))
        DeploymentManager(workspace, config).deploy_video_stack()
        refresh_image_model_catalog(config)
    except Exception as error:
        state = load_state(workspace)
        state["bootstrap"] = {"status": "failed", "completed_at": int(time.time()), "elapsed_ms": round((time.monotonic() - bootstrap_started) * 1000), "detail": str(error), "log": "logs/bootstrap.log"}
        save_state(workspace, state)
        log_event("service preparation failed", elapsed_ms=state["bootstrap"]["elapsed_ms"], reason=str(error))
        return
    state = load_state(workspace)
    state["bootstrap"] = {"status": "ready", "completed_at": int(time.time()), "elapsed_ms": round((time.monotonic() - bootstrap_started) * 1000)}
    save_state(workspace, state)
    log_event("service preparation completed", elapsed_ms=state["bootstrap"]["elapsed_ms"])


def _windows_pid_alive(pid: int, kernel32: Any | None = None, last_error: Any | None = None) -> bool:
    """Check process state without treating a stale Windows PID as alive."""
    if pid <= 0:
        return False
    if kernel32 is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if last_error is None:
        last_error = ctypes.get_last_error
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    handle = open_process(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        error = last_error()
        if error in {87, 1168}:  # ERROR_INVALID_PARAMETER, ERROR_NOT_FOUND
            return False
        # Access denied and unknown errors are inconclusive. Keep the record so
        # callers will still require ownership verification before stopping it.
        return True
    try:
        wait = kernel32.WaitForSingleObject
        wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        wait.restype = wintypes.DWORD
        result = wait(handle, 0)
        if result == 0:  # WAIT_OBJECT_0: process has exited
            return False
        if result == 258:  # WAIT_TIMEOUT: process is still running
            return True
        return True
    finally:
        close = kernel32.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        close(handle)


def _windows_terminate_pid(pid: int, marker: str, timeout_ms: int = 5000) -> tuple[bool, str | None]:
    """Force-terminate a process after rechecking its marker through an open handle."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    handle = open_process(0x00100000 | 0x1000 | 0x0001, False, pid)  # SYNCHRONIZE | QUERY_LIMITED | TERMINATE
    if not handle:
        error = ctypes.get_last_error()
        if error in {87, 1168}:
            return True, None
        return False, f"OpenProcess failed with Windows error {error}"
    try:
        # Keep this handle open while checking the command line. Windows cannot
        # recycle the PID until the handle closes, so the marker check and
        # TerminateProcess apply to the same process object.
        line = command_line(pid)
        if not line or marker.lower() not in line.lower():
            return False, "Atom process marker could not be verified on the open Windows process"
        terminate = kernel32.TerminateProcess
        terminate.argtypes = [wintypes.HANDLE, wintypes.UINT]
        terminate.restype = wintypes.BOOL
        if not terminate(handle, 1):
            error = ctypes.get_last_error()
            # The process may have exited between opening the handle and the
            # termination request. A signaled handle confirms that outcome.
            wait = kernel32.WaitForSingleObject
            wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            wait.restype = wintypes.DWORD
            if wait(handle, 0) == 0:
                return True, None
            return False, f"TerminateProcess failed with Windows error {error}"
        wait = kernel32.WaitForSingleObject
        wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        wait.restype = wintypes.DWORD
        if wait(handle, timeout_ms) == 0:
            return True, None
        return False, "process did not exit before the termination timeout"
    finally:
        close = kernel32.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        close(handle)


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def command_line(pid: int) -> str | None:
    if os.name != "nt": return None
    code, output = run_command(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", f"(Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}').CommandLine"])
    if code == 0 and output:
        return output.strip()
    code, output = run_command(["wmic", "process", "where", f"processid={pid}", "get", "CommandLine", "/value"])
    if code == 0 and "CommandLine=" in output: return output.split("CommandLine=", 1)[1].strip()
    return None


def process_executable(pid: int) -> str | None:
    """Return the Windows executable path for a process owned by this user."""
    if os.name != "nt":
        return None
    process = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if process:
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            size = ctypes.c_ulong(len(buffer))
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
                return buffer.value
        finally:
            ctypes.windll.kernel32.CloseHandle(process)
    code, output = run_command(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", f"(Get-Process -Id {pid}).Path"])
    if code == 0 and output:
        return output.strip()
    code, output = run_command(["wmic", "process", "where", f"processid={pid}", "get", "ExecutablePath", "/value"])
    if code == 0 and "ExecutablePath=" in output:
        return output.split("ExecutablePath=", 1)[1].strip()
    return None


def same_path(left: str, right: str) -> bool:
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def is_owned_process(record: dict | None, pid: int, expected_executable: str | None = None) -> bool:
    if not record or record.get("pid") != pid or not record.get("marker") or not pid_alive(pid): return False
    line = command_line(pid)
    if line:
        return record["marker"].lower() in line.lower()
    executable = record.get("executable") or expected_executable
    observed_executable = process_executable(pid)
    return isinstance(executable, str) and bool(observed_executable) and same_path(executable, observed_executable)


def start_managed_runtime(workspace: Path, config: dict, model: str) -> dict:
    state = load_state(workspace)
    active = state.get("runtime_process")
    probe = runtime_probe(config)
    log_event("llama-server local probe", model=model, endpoint=probe["endpoint"], port_open=probe["port_open"], health=probe["health"], models=probe["models"], model_available=model in probe["model_ids"])
    if runtime_ready_for_model(probe, model):
        log_event("llama-server ready", model=model, action="reused")
        return {**(active if isinstance(active, dict) else {}), "managed": bool(active), "reused": True, "probe": probe}
    if isinstance(active, dict) and pid_alive(active.get("pid", -1)):
        if not probe["port_open"]:
            # A live PID with no listener cannot prevent recovery. Leave it alone and replace the stale Atom record.
            state["runtime_process"] = None
            save_state(workspace, state)
            log_event("stale runtime record ignored", pid=active.get("pid"), model=active.get("model"), reason="local port is closed")
        else:
            try:
                stop_managed_runtime(workspace)
                reason = "model switch" if active.get("model") != model else "unhealthy API"
                log_event("llama-server restarting", model=model, reason=reason)
            except AtomError as error:
                log_event("llama-server restart blocked", model=model, pid=active.get("pid"), reason=str(error))
                raise AtomError(f"llama-server listens on {probe['endpoint']} but Atom could not safely switch or restart it: {error}. See logs/llama-server.log.", 503, "runtime_unavailable") from error
    registered = state.get("models", {}).get(model)
    executable = find_llama_server(config, workspace)
    if not registered or not Path(registered.get("path", "")).is_file(): raise AtomError("Model is not installed", 404, "model_not_found")
    if not executable: raise AtomError("llama-server is not installed", 503, "runtime_unavailable")
    command = [executable, "-m", registered["path"], "--host", "127.0.0.1", "--port", "8080", "--no-webui", "--alias", model]
    definition = config.get("deployments", {}).get("models", {}).get(model, {})
    mmproj_name = definition.get("mmproj_model") if isinstance(definition, dict) else None
    if isinstance(mmproj_name, str):
        mmproj = load_state(workspace).get("models", {}).get(mmproj_name, {})
        if not Path(str(mmproj.get("path", ""))).is_file():
            raise AtomError(f"Required model component is not installed: {mmproj_name}", 503, "model_component_missing")
        command.extend(["--mmproj", str(mmproj["path"])])
    if model == "d1-omni-600m":
        command.extend(["--batch-size", "4096", "--ubatch-size", "4096"])
    fit_target = int(config.get("gpu", {}).get("image_reserve_memory_mb", 2304))
    help_text = runtime_help_text(executable)
    model_profile = config.get("runtime", {}).get("model_profiles", {}).get(model, {})
    if not isinstance(model_profile, dict):
        model_profile = {}
    tuning_args, tuning = llama_tuning_args(model_profile, help_text, bool(config.get("gpu", {}).get("enabled")), fit_target)
    command.extend(tuning_args)
    logs = workspace / "logs"; logs.mkdir(exist_ok=True)
    log = (logs / "llama-server.log").open("ab")
    log_offset = log.tell()
    creation = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    log_event("starting llama-server", model=model, endpoint=config["runtime"]["endpoint"])
    log_event("llama-server GPU policy", model=model, live_free_memory_mb=nvidia_info().get("memory_free_mb"), image_reserve_mb=fit_target, applied=tuning["applied"], unsupported=tuning["unsupported"])
    service_started = time.monotonic()
    try:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, creationflags=creation, cwd=str(workspace))
    finally:
        log.close()
    state["runtime_process"] = {"pid": process.pid, "marker": Path(executable).name, "executable": str(Path(executable).resolve()), "managed": True, "model": model, "started_at": int(time.time()), "log_offset": log_offset, "fit_target_mb": tuning["applied"].get("fit_target_mb", 0), "tuning": tuning}; save_state(workspace, state)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        probe = runtime_probe(config)
        if runtime_ready_for_model(probe, model):
            acceleration = llama_acceleration_status(config, workspace)
            state = load_state(workspace)
            if isinstance(state.get("runtime_process"), dict):
                state["runtime_process"]["acceleration"] = acceleration
                state["runtime_process"]["startup_elapsed_ms"] = round((time.monotonic() - service_started) * 1000)
                state["runtime_process"]["gpu_free_memory_on_ready_mb"] = nvidia_info().get("memory_free_mb")
                save_state(workspace, state)
            log_event("llama-server ready", model=model, action="started", pid=process.pid, startup_elapsed_ms=state["runtime_process"].get("startup_elapsed_ms"), gpu_free_memory_mb=state["runtime_process"].get("gpu_free_memory_on_ready_mb"))
            log_event("llama-server acceleration", model=model, status=acceleration["status"], device=acceleration.get("device"), offloaded_layers=acceleration.get("offloaded_layers"))
            return {**state["runtime_process"], "probe": probe}
        if process.poll() is not None: break
        time.sleep(.25)
    try:
        stop_managed_runtime(workspace)
    except AtomError as error:
        log_event("runtime cleanup skipped", reason=str(error))
    log_event("llama-server API did not become ready", model=model, log=str(workspace / "logs" / "llama-server.log"))
    raise AtomError("Managed llama-server did not become ready", 503, "runtime_unavailable")


def release_managed_text_runtime_for_image(workspace: Path, wait_seconds: float = 10.0) -> dict[str, Any]:
    """Release only Atom-owned llama.cpp VRAM before a prioritized image job."""
    state = load_state(workspace)
    record = state.get("runtime_process")
    if not isinstance(record, dict):
        return {"stopped": False, "reason": "no_managed_runtime"}
    if not record.get("managed"):
        return {"stopped": False, "reason": "runtime_not_managed"}
    pid = record.get("pid")
    model = record.get("model")
    started = time.monotonic()
    if not isinstance(pid, int) or not pid_alive(pid):
        state["runtime_process"] = None
        save_state(workspace, state)
        log_event("stale text runtime record cleared for image", model=model, pid=pid)
        return {"stopped": False, "reason": "stale_runtime_record"}
    stop_managed_runtime(workspace)
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while isinstance(pid, int) and pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    still_alive = isinstance(pid, int) and pid_alive(pid)
    free_mb = nvidia_info().get("memory_free_mb")
    log_event("text runtime released for image", model=model, pid=pid, stopped=not still_alive,
              elapsed_ms=round((time.monotonic() - started) * 1000), gpu_free_memory_mb=free_mb)
    if still_alive:
        raise AtomError("Atom stopped llama-server but it still holds resources; image generation was not started. Check logs/bootstrap.log.", 503, "runtime_shutdown_timeout")
    return {"stopped": True, "model": model, "elapsed_ms": round((time.monotonic() - started) * 1000), "gpu_free_memory_mb": free_mb}


def stop_managed_runtime(workspace: Path) -> bool:
    state = load_state(workspace); record = state.get("runtime_process")
    if not record: return False
    pid = record.get("pid")
    runtime = state.get("runtime") if isinstance(state.get("runtime"), dict) else {}
    expected_executable = runtime.get("executable") if isinstance(runtime.get("executable"), str) else None
    # Older Atom records did not store an executable path. Compare the live process to the registered runtime before stopping it.
    observed_executable = process_executable(pid) if isinstance(pid, int) else None
    if not is_owned_process(record, pid, expected_executable):
        log_event("runtime ownership verification failed", pid=pid, expected=expected_executable or "unknown", observed=observed_executable or "unavailable")
        raise AtomError("Cannot verify runtime process ownership", 409, "process_not_owned")
    if os.name == "nt": subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else: os.kill(pid, signal.SIGTERM)
    state["runtime_process"] = None; save_state(workspace, state); return True


def run_hyperframes_render(server: "AtomHTTPServer", value: dict, owner: str = "", cancel: threading.Event | None = None, on_start: Callable[[], None] | None = None) -> dict:
    """Render a HyperFrames project on this server. One media render runs at a time, and a GPU render also excludes image and video work."""
    provider = value.get("provider", "remote.cpu")
    started = time.monotonic()
    samples: list[dict[str, Any]] = []
    finished = threading.Event()

    def sample_gpu() -> None:
        while not finished.is_set():
            sample = capture_gpu_sample(server.workspace)
            if sample.get("available"):
                samples.append(sample)
            finished.wait(GPU_SAMPLE_INTERVAL_SECONDS)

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
                    current = capture_gpu_sample(server.workspace)
                    if current.get("available") and (current.get("memory_free_mb") or 0) < minimum_free:
                        raise AtomError(f"GPU memory is busy: HyperFrames needs {minimum_free} MB free to preserve capacity for image generation; {current.get('memory_free_mb')} MB is free", 429, "gpu_busy")
                    if current.get("available"):
                        samples.append(current)
                    sampler.start()
                    result = server.hyperframes.render(value, provider)
            else:
                if on_start is not None:
                    on_start()
                result = server.hyperframes.render(value, provider)
    except HyperFramesServiceError as error:
        raise AtomError(str(error), error.status, error.code) from error
    finally:
        finished.set()
        if sampler.is_alive():
            sampler.join(timeout=2)
    result["execution"]["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    if provider == "remote.gpu":
        result["execution"]["gpu_metrics"] = summarize_gpu_samples(samples)
    log_event("HyperFrames remote render completed", provider=provider, elapsed_ms=result["execution"]["elapsed_ms"], duration_seconds=result["video"].get("duration_seconds"), job=owner or "-")
    return result


class AtomHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, address: tuple[str, int], workspace: Path):
        self.workspace = workspace; self.config = load_config(workspace); self.credentials = load_credentials(workspace)
        self.pairing_lock = threading.Lock(); self.inference_lock = threading.Lock(); self.graphics_lock = threading.Lock(); self.image_lock = threading.Lock(); self.gpu_admission = GpuAdmissionGate(); self.graphics_status_lock = threading.Lock(); self.media_render_lock = threading.Lock()
        self.graphics_status_cache: dict[str, Any] | None = None; self.graphics_status_checked_at = 0.0
        self.deployments = DeploymentManager(workspace, self.config)
        self.hyperframes = HyperFramesServiceManager(workspace, self.config)
        self.jobs = JobTable(workspace / "jobs")
        self._watchdog_stop = threading.Event()
        threading.Thread(target=self._watch, name="atom-watchdog", daemon=True).start()
        super().__init__(address, AtomHandler)

    def _watch(self) -> None:
        """Free the GPU of an operation that never ends, fail the jobs that ran too long or went silent, and forget the old ones."""
        while not self._watchdog_stop.wait(WATCHDOG_SECONDS):
            try:
                for lease in self.gpu_admission.sweep_expired():
                    log_event("gpu lease expired", kind=lease.kind, owner=lease.owner or "-")
                    job = self.jobs.get(lease.owner) if lease.owner else None
                    if job is not None:
                        job.cancel.set()
                for reason, identifiers in self.jobs.sweep().items():
                    for identifier in identifiers:
                        log_event(f"job {reason}", job=identifier)
            except Exception as error:  # noqa: BLE001 - the watchdog must not die
                log_event("watchdog error", reason=type(error).__name__)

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
                from server_graphics import probe_gpu
                result = probe_gpu()
            except ImportError as error:
                result = {"status": "not-installed", "gpu_accelerated": False, "reason": str(error)}
            self.graphics_status_cache = result
            self.graphics_status_checked_at = time.monotonic()
            return dict(result)


class JobShim:
    """What the methods of a handler need when a job calls them: the server, and the job that asks."""

    def __init__(self, server: "AtomHTTPServer", job: Job) -> None:
        self.server, self.job = server, job


def _sniff_media_type(data: bytes) -> str:
    return "image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg" if data.startswith(b"\xff\xd8\xff") else "application/octet-stream"


def run_image_job(server: "AtomHTTPServer", value: dict, job: Job, workspace: Path) -> JobResult:
    started = time.monotonic()
    shim = JobShim(server, job)
    with server.gpu_admission.image(owner=job.id, seconds=job.deadline_seconds + 60), server.image_lock:
        job.check_cancelled()
        job.running()
        log_event("image generation admitted", queued_images=server.gpu_admission.status()["queued_images"], job=job.id, request=job.request_id)
        result = shim._generate_image(value)  # type: ignore[attr-defined]
    data = base64.b64decode(result["data"][0]["b64_json"])
    path = workspace / "result.bin"
    path.write_bytes(data)
    record = {key: result[key] for key in ("profile", "seed", "resolved_seed") if key in result}
    record["execution"] = {"elapsed_ms": round((time.monotonic() - started) * 1000), "gpu": result.get("gpu_metrics", {}), "resource_policy": result.get("resource_policy", {})}
    return JobResult(path, _sniff_media_type(data), record)


def run_render_job(server: "AtomHTTPServer", value: dict, job: Job, workspace: Path) -> JobResult:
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
    timeout = RESPONSE_SOCKET_TIMEOUT_SECONDS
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
            log_event("response not delivered", path=self.path, status=status, bytes=len(body), seconds=round(time.monotonic() - started, 1), reason=type(error).__name__)
            self.close_connection = True
            return
        elapsed = time.monotonic() - started
        if len(body) > 1024 * 1024 or elapsed > 5:
            log_event("response delivered", path=self.path, status=status, bytes=len(body), seconds=round(elapsed, 1))
    def _error(self, error: AtomError) -> None: self._json(error.status, {"error": {"code": error.code, "message": str(error)}})
    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", ""); prefix = "Bearer "
        return header.startswith(prefix) and token_is_valid(load_credentials(self.server.workspace), header[len(prefix):])
    def _body(self, maximum: int = MAX_BODY) -> dict:
        raw_length = self.headers.get("Content-Length")
        try: length = int(raw_length or "-1")
        except ValueError: raise AtomError("Content-Length is invalid", 400)
        if length < 0: raise AtomError("Content-Length is required", 411)
        if length > maximum: raise AtomError("Request body exceeds limit", 413, "request_too_large")
        try: value = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError): raise AtomError("Request body must be JSON", 400, "invalid_json")
        if not isinstance(value, dict): raise AtomError("Request body must be a JSON object")
        return value
    def _guard(self) -> bool:
        if not self._authorized(): self._json(401, {"error": {"code": "unauthorized", "message": "Bearer token required"}}); return False
        return True
    def do_GET(self) -> None:
        self._begin()
        if not self._guard(): return
        try:
            if self.path == "/health": self._json(200, {"status": "ok", "id": self.server.config["id"], "package": SERVER_PACKAGE, "version": SERVER_VERSION, "api_version": API_VERSION})
            elif self.path == "/logs": self._logs()
            elif self.path == "/system":
                system = discover_system(self.server.config, self.server.workspace)
                system["gpu_admission"] = self.server.gpu_admission.status()
                state = load_state(self.server.workspace)
                system["bootstrap"] = state.get("bootstrap", {"status": "not_started"})
                video = state.get("video_profile", {})
                system["video"] = {"id": video.get("id", self.server.config.get("video", {}).get("default_profile")), "ready": bool(video.get("ready"))}
                self._json(200, system)
            elif self.path == "/status":
                report = node_status(self.server.workspace, self.server.config)
                report["services"] = {"hyperframes": self.server.hyperframes.status()}
                report["api_version"] = API_VERSION
                report["activity"] = self._activity()
                self._json(200, report)
            elif self.path == "/ready": self._ready()
            elif self.path == "/image/status": self._json(200, image_probe(self.server.config))
            elif self.path == "/graphics/status":
                self._json(200, self.server.graphics_status())
            elif self.path == "/video/status":
                state = load_state(self.server.workspace)
                configured = self.server.config.get("video", {})
                t2v_id = str(configured.get("default_profile", ""))
                i2v_id = str(configured.get("image_to_video_profile", ""))
                image_runtime = image_probe(self.server.config)
                runtime_ready = bool(image_runtime["model_api"] and image_runtime["models"])
                catalog_paths = image_model_catalog_paths(self.server.config) if runtime_ready else None
                t2v_ready = runtime_ready and video_profile_is_ready(state, t2v_id, allow_legacy_default=True) and video_profile_catalogued(self.server.config, t2v_id, catalog_paths)
                i2v_ready = runtime_ready and bool(i2v_id) and video_profile_is_ready(state, i2v_id) and video_profile_catalogued(self.server.config, i2v_id, catalog_paths)
                self._json(200, {"id": t2v_id, "ready": t2v_ready, "tasks": {
                    "text_to_video": "ready" if t2v_ready else "blocked",
                    "image_to_video": "ready" if i2v_ready else "blocked",
                }})
            elif self.path == "/models": self._models()
            elif self.path == "/capabilities": self._capabilities()
            elif self.path == "/skills": self._skills()
            elif self.path == "/v1/models": self._models_openai()
            elif self.path.startswith("/jobs/"): self._job_get(self.path.split("?", 1)[0][6:])
            else: raise AtomError("Endpoint not found", 404, "not_found")
        except AtomError as error: self._error(error)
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
        state = load_state(self.server.workspace); external: list[Any] = []
        try:
            status, response = runtime_request(self.server.config, "GET", "/v1/models")
            if status < 300: external = response.get("data", [])
        except AtomError: pass
        catalog = self.server.config.get("deployments", {}).get("models", {})
        self._json(200, {"installed": [{"id": key, **value} for key, value in state.get("models", {}).items()], "available": external, "external": bool(external), "catalog": [{"id": key, "role": value.get("role", "text"), "version": value.get("version"), "installed": key in state.get("models", {}), "mmproj_model": value.get("mmproj_model")} for key, value in catalog.items() if isinstance(value, dict) and value.get("role") != "artifact"]})
    def _capabilities(self) -> None:
        self._json(200, {"provider": "atom", "api_compatibility": "OpenAI chat completions plus Atom inference and remote Skill endpoints", "endpoints": {"agent": "POST /v1/chat/completions", "decision": "POST /decide", "extraction": "POST /extract", "image": "POST /image", "video": "POST /video", "skills": "GET /skills", "skill_execution": "POST /skills/run", "gpu_graphics_status": "GET /graphics/status"}, "models": {"agent": self.server.config.get("models", {}).get("agent", self.server.config.get("default_model")), "decision": self.server.config.get("models", {}).get("decision", []), "extraction": self.server.config.get("models", {}).get("extraction")}, "decision_protocol": "System One via llama.cpp /v1/systemone", "image_profile": self.server.config.get("image", {}).get("default_profile"), "video_profile": self.server.config.get("video", {}).get("default_profile"), "remote_skills": {"execution_host": "atom-server", "image_generation": "stable-diffusion.cpp/CUDA", "image_motion": "Chromium WebGL2/ANGLE-D3D11", "hyperframes_rendering": "HyperFrames Producer with remote.cpu and remote.gpu providers", "motion_planning": "Atom CPU"}})
    def _skills(self) -> None:
        probe = image_probe(self.server.config)
        image_ready = bool(probe.get("model_api") and probe.get("models"))
        try:
            from media_motion import SKILLS as motion_skills
        except ImportError:
            motion_skills = ()
        graphics = self.server.graphics_status()
        graphics_status = "ready" if graphics.get("gpu_accelerated") else "unverified" if graphics.get("status") == "unverified" else "blocked"
        skills = [{"id": "image.generate", "status": "ready" if image_ready else "blocked", "location": "windows-gpu", "backend": "stable-diffusion.cpp/cuda"}, {"id": "motion.image", "status": graphics_status, "location": "windows-gpu", "backend": graphics.get("backend"), "device": graphics.get("renderer"), "reason": graphics.get("reason")}]
        skills.extend({"id": name, "status": "ready", "location": "windows-cpu", "backend": "atom-motion-plan"} for name in motion_skills)
        rendering = self.server.hyperframes.status()
        cpu_provider = rendering["providers"].get("remote.cpu", {})
        gpu_provider = rendering["providers"].get("remote.gpu", {})
        skills.append({"id": "hyperframes.render", "status": "ready" if "ready" in {cpu_provider.get("status"), gpu_provider.get("status")} else "blocked", "location": "atom-server", "engine": "HyperFrames Producer", "providers": rendering["providers"]})
        self._json(200, {"schema": "atom.skill-catalog/v1", "server_version": SERVER_VERSION, "skills": skills, "rendering": rendering})

    def _skill_run(self, body: dict) -> None:
        skill, value = body.get("skill"), body.get("input", {})
        if not isinstance(skill, str) or not isinstance(value, dict):
            raise AtomError("skill and object input are required")
        if skill == "hyperframes.render":
            result = run_hyperframes_render(self.server, value)
            self._json(200, result)
            return
        if skill in {"image.generate", "prompt-to-image"}:
            started = time.monotonic()
            with self.server.gpu_admission.image(), self.server.image_lock:
                log_event("image generation admitted", queued_images=self.server.gpu_admission.status()["queued_images"])
                result = self._generate_image(value)
            result["skill"] = "image.generate"
            result["execution"] = {"host": "atom-server", "platform": "windows", "location": "windows-gpu", "backend": "stable-diffusion.cpp/cuda", "elapsed_ms": round((time.monotonic() - started) * 1000), "gpu": result.pop("gpu_metrics", {}), "resource_policy": result.pop("resource_policy", {})}
            self._json(200, result)
            return
        if skill in {"motion.image", "graphics.webgl-motion"}:
            try:
                from server_graphics import GraphicsError, render_image_motion
            except ImportError as error:
                raise AtomError("GPU motion runtime is not installed. Update Atom Server on Windows.", 503, "graphics_runtime_unavailable") from error
            started = time.monotonic()
            samples: list[dict[str, Any]] = []
            finished = threading.Event()

            def sample_gpu() -> None:
                while not finished.is_set():
                    sample = capture_gpu_sample(self.server.workspace)
                    if sample.get("available"):
                        samples.append(sample)
                    finished.wait(GPU_SAMPLE_INTERVAL_SECONDS)

            sampler = threading.Thread(target=sample_gpu, daemon=True)
            try:
                with self.server.gpu_admission.background(), self.server.graphics_lock:
                    initial_sample = capture_gpu_sample(self.server.workspace)
                    minimum_free = max(
                        int(self.server.config.get("gpu", {}).get("minimum_free_memory_mb", 1024)),
                        int(self.server.config.get("gpu", {}).get("image_reserve_memory_mb", 2304)),
                    )
                    if initial_sample.get("available") and (initial_sample.get("memory_free_mb") or 0) < minimum_free:
                        raise AtomError(f"GPU memory is busy: motion rendering needs {minimum_free} MB free to preserve capacity for image generation; {initial_sample.get('memory_free_mb')} MB is free", 429, "gpu_busy")
                    if initial_sample.get("available"):
                        samples.append(initial_sample)
                    sampler.start()
                    result = render_image_motion(value)
            except AtomError:
                raise
            except GraphicsError as error:
                raise AtomError(str(error), 400, "graphics_input_invalid") from error
            finally:
                finished.set()
                if sampler.is_alive():
                    sampler.join(timeout=2)
            result["execution"]["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            result["execution"]["gpu_metrics"] = summarize_gpu_samples(samples)
            log_event("remote GPU motion Skill completed", skill="motion.image", backend=result["execution"].get("backend"), renderer=result["execution"].get("gpu_renderer"), elapsed_ms=result["execution"].get("elapsed_ms"), gpu_peak_utilization=result["execution"]["gpu_metrics"].get("peak_utilization_gpu_percent"))
            self._json(200, result)
            return
        if skill.startswith("motion."):
            try:
                from media_motion import SKILLS as motion_skills, apply_skill as apply_motion_skill
            except ImportError as error:
                raise AtomError("Server motion Skills are not installed. Update Atom Server.", 503, "motion_runtime_unavailable") from error
            if skill not in motion_skills:
                raise AtomError(f"Unknown motion Skill: {skill}", 404, "skill_not_found")
            project, config = value.get("project"), value.get("config", {})
            scene_id, cues = value.get("scene_id"), value.get("caption_cues")
            if not isinstance(project, dict) or not isinstance(config, dict):
                raise AtomError("input.project and input.config must be objects")
            if cues is not None and not isinstance(cues, dict):
                raise AtomError("input.caption_cues must be an object")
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
                raise AtomError(f"Motion Skill failed validation: {error}", 400, "skill_input_invalid") from error
            self._json(200, {"status": "completed", "skill": skill, "output": {"project": output_project, "motion_plan": motion_plan}, "execution": {"host": "atom-server", "platform": "windows", "location": "windows-cpu", "backend": "atom-motion-plan", "elapsed_ms": round((time.monotonic() - started) * 1000)}, "metadata": {"schema": result.get("schema")}})
            return
        raise AtomError(f"Skill is not registered on Atom Server: {skill}", 404, "skill_not_found")

    def _models_openai(self) -> None:
        models = self.server.config.get("deployments", {}).get("models", {})
        self._json(200, {"object": "list", "data": [{"id": key, "object": "model", "owned_by": "atom", "role": value.get("role", "text")} for key, value in models.items() if isinstance(value, dict) and value.get("role") != "artifact"]})
    def do_POST(self) -> None:
        self._begin()
        try:
            body = self._body(MAX_SKILL_BODY if self.path == "/skills/run" else MAX_BODY)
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
            elif self.path == "/skills/run": self._skill_run(body)
            elif self.path == "/jobs": self._job_submit(body)
            elif self.path == "/video":
                with self.server.gpu_admission.background():
                    self._video(body)
            else: raise AtomError("Endpoint not found", 404, "not_found")
        except AtomError as error: self._error(error)
    def do_DELETE(self) -> None:
        self._begin()
        if not self._guard(): return
        try:
            if not self.path.startswith("/jobs/"): raise AtomError("Endpoint not found", 404, "not_found")
            try: job = self.server.jobs.cancel(self.path.split("?", 1)[0][6:])
            except JobError as error: raise AtomError(str(error), error.status, error.code) from error
            log_event("job cancel requested", job=job.id, state=job.state, request=self.request_id)
            self._json(200, job.to_dict())
        except AtomError as error: self._error(error)
    def _ready(self) -> None:
        """Ready means that it can do the work: the setup is done and at least one capability is ready. `/health` only says that the process answers."""
        bootstrap = load_state(self.server.workspace).get("bootstrap", {"status": "not_started"})
        capabilities = node_status(self.server.workspace, self.server.config).get("capabilities", {})
        usable = sorted(name for name, state in capabilities.items() if state == "ready")
        self._json(200, {"ready": bootstrap.get("status") in ("ready", "complete", "completed") and bool(usable), "bootstrap": bootstrap, "capabilities_ready": usable})
    def _activity(self) -> dict:
        """What the server is doing now and who waits, which a client reads to say why it waits."""
        gate = self.server.gpu_admission.status()
        return {
            "jobs": [{"id": job.id, "kind": job.kind, "state": job.state, "started_at": job.started_at, "progress": job.progress, "eta_seconds": job.eta_seconds()} for job in self.server.jobs.active()],
            "gpu": gate,
        }
    def _job_submit(self, body: dict) -> None:
        kind, value, key = body.get("kind"), body.get("input"), body.get("idempotency_key")
        if kind not in ("image", "render"): raise AtomError("kind must be image or render", 400, "job_kind_invalid")
        if not isinstance(value, dict): raise AtomError("input must be an object", 400, "job_input_invalid")
        if key is not None and (not isinstance(key, str) or not 1 <= len(key) <= 128): raise AtomError("idempotency_key must be 1 to 128 characters", 400, "job_key_invalid")
        server, request_id = self.server, self.request_id
        if kind == "image":
            deadline = IMAGE_JOB_SECONDS
            def runner(job: Job, workspace: Path) -> JobResult: return run_image_job(server, value, job, workspace)
        else:
            milliseconds = value.get("max_render_ms", 15 * 60 * 1000)
            deadline = (milliseconds / 1000.0 + 120.0) if isinstance(milliseconds, int) and not isinstance(milliseconds, bool) and milliseconds > 0 else 1020.0
            def runner(job: Job, workspace: Path) -> JobResult: return run_render_job(server, value, job, workspace)
        job, created = server.jobs.submit(kind, runner, request_id=request_id, key=key, deadline_seconds=deadline)
        log_event("job accepted" if created else "job already exists", job=job.id, kind=kind, request=request_id)
        self._json(202 if created else 200, {**job.to_dict(), "created": created})
    def _job_get(self, rest: str) -> None:
        identifier, _, part = rest.partition("/")
        job = self.server.jobs.get(identifier)
        if job is None:
            legacy = load_state(self.server.workspace).get("jobs", {}).get(identifier)  # a deployment started by `/deploy`
            if not legacy or part: raise AtomError("Job not found", 404, "job_not_found")
            self._json(200, legacy); return
        if part == "":
            self._json(200, job.to_dict()); return
        if part != "result": raise AtomError("Endpoint not found", 404, "not_found")
        try: _job, path = self.server.jobs.result_file(identifier)
        except JobError as error: raise AtomError(str(error), error.status, error.code) from error
        size = path.stat().st_size
        try: span = parse_range(self.headers.get("Range"), size)
        except JobError as error: raise AtomError(str(error), error.status, error.code) from error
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
            log_event("response not delivered", path=self.path, status=206 if span else 200, bytes=sent, of=end - start + 1, seconds=round(time.monotonic() - began, 1), reason=type(error).__name__, request=self.request_id)
            self.close_connection = True
            return
        log_event("result delivered", job=job.id, bytes=sent, seconds=round(time.monotonic() - began, 1), request=self.request_id)
    def _pair(self, body: dict) -> None:
        code, name = body.get("code"), body.get("name")
        if not isinstance(code, str) or not isinstance(name, str):
            raise AtomError("code and name are required")
        with self.server.pairing_lock:
            token, client = consume_pairing(self.server.workspace, code, name, self.client_address[0])
        log_event("client paired", client=client["name"], address=self.client_address[0])
        self._json(201, {"token": token, "client": client}, no_store=True)
    def _runtime(self, body: dict) -> None:
        action = body.get("action")
        if action == "start": self._json(200, {"status": "running", "runtime": start_managed_runtime(self.server.workspace, self.server.config, body.get("model"))})
        elif action == "stop": self._json(200, {"status": "stopped", "stopped": stop_managed_runtime(self.server.workspace)})
        else: raise AtomError("action must be start or stop")
    def _run(self, body: dict) -> None:
        model, input_value = body.get("model", self.server.config.get("models", {}).get("code", self.server.config["default_model"])), body.get("input")
        if not isinstance(model, str) or not isinstance(input_value, dict) or not isinstance(input_value.get("prompt"), str): raise AtomError("input.prompt is required")
        if model in self.server.config.get("deployments", {}).get("models", {}):
            with self.server.gpu_admission.background(), self.server.inference_lock:
                self._load_registered_model(model)
                self._run_loaded(model, input_value)
            return
        with self.server.gpu_admission.background():
            if not runtime_connected(self.server.config): raise AtomError("llama-server is unavailable", 503, "runtime_unavailable")
            installed = load_state(self.server.workspace).get("models", {})
            status, models = runtime_request(self.server.config, "GET", "/v1/models")
            external_ids = {item.get("id") for item in models.get("data", []) if isinstance(item, dict)} if status < 400 else set()
            if model not in installed and model not in external_ids:
                raise AtomError("Model is not installed or available from llama-server", 404, "model_not_found")
            payload = {"model": model, "messages": [{"role": "user", "content": input_value["prompt"]}], "stream": False}
            if isinstance(input_value.get("max_tokens"), int) and 1 <= input_value["max_tokens"] <= 8192: payload["max_tokens"] = input_value["max_tokens"]
            log_event("llama-server inference requested", model=model)
            status, response = runtime_request(self.server.config, "POST", "/v1/chat/completions", payload)
            if status >= 400: self._json(status, response); return
            try: text = response["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError): raise AtomError("Runtime returned an invalid completion", 502, "runtime_response_invalid")
            log_event("llama-server inference completed", model=model)
            self._json(200, {"model": model, "output": {"text": text}, "status": "completed", "metadata": {"runtime": response}})
    def _openai_chat(self, body: dict) -> None:
        model = body.get("model", self.server.config.get("models", {}).get("code", self.server.config["default_model"]))
        messages = body.get("messages")
        if not isinstance(model, str) or not isinstance(messages, list) or not messages:
            raise AtomError("model and nonempty messages are required")
        for message in messages:
            if not isinstance(message, dict) or not isinstance(message.get("content"), str):
                raise AtomError("messages must contain text content")
        if not any(message["content"].strip() for message in messages):
            raise AtomError("messages must contain nonempty text content")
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
            raise AtomError(f"Model is not available for inference: {model}", 404, "model_not_found")
        manager = self.server.deployments
        state = load_state(self.server.workspace)
        names = [definition.get("mmproj_model"), model]
        for name in names:
            if not isinstance(name, str):
                continue
            installed = load_state(self.server.workspace).get("models", {}).get(name, {})
            path = Path(str(installed.get("path", "")))
            registered = config.get("deployments", {}).get("models", {}).get(name, {})
            if not path.is_file() or not verify_checksum(path, str(registered.get("sha256", ""))):
                job = manager.start("model", name)
                wait_for_deployment(self.server.workspace, str(job["id"]))
        start_managed_runtime(self.server.workspace, config, model)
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
                raise AtomError("input.messages must contain text messages")
        elif isinstance(prompt, str) and prompt.strip():
            messages = [{"role": "user", "content": prompt}]
        else:
            raise AtomError("input.prompt is required")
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
        with GpuSampler(lambda: capture_gpu_sample(self.server.workspace), GPU_SAMPLE_INTERVAL_SECONDS) as gpu_sampler:
            status, response = runtime_request(self.server.config, "POST", "/v1/chat/completions", payload)
        if status >= 400:
            raise AtomError(f"Model inference failed: {response}", 502, "runtime_inference_failed")
        try:
            text = str(response["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError):
            raise AtomError("Runtime returned an invalid completion", 502, "runtime_response_invalid")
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
            "gpu": summarize_gpu_samples(gpu_sampler.samples),
        }
        return text, usage
    def _decide(self, body: dict) -> None:
        model = body.get("model", self.server.config.get("models", {}).get("decision", ["d1-3b"])[0])
        if not isinstance(model, str) or model not in self.server.config.get("models", {}).get("decision", []):
            raise AtomError("model must be one of the registered decision models", 400, "invalid_model")
        if "questions" not in body or not isinstance(body.get("questions"), dict) or not body["questions"]:
            raise AtomError("questions must be a nonempty object with typed System One questions")
        payload = {key: value for key, value in body.items() if key in ("state", "questions", "images", "files")}
        if "state" not in payload:
            payload["state"] = None
        inference_started = time.monotonic()
        with self.server.gpu_admission.background(), self.server.inference_lock:
            self._load_registered_model(model)
            with GpuSampler(lambda: capture_gpu_sample(self.server.workspace), GPU_SAMPLE_INTERVAL_SECONDS) as gpu_sampler:
                status, response = runtime_request(self.server.config, "POST", "/v1/systemone", payload)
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
            "gpu": summarize_gpu_samples(gpu_sampler.samples),
        }
        response["usage"] = usage
        self._json(200, {"model": model, "status": "completed", "decisions": response})
    def _extract(self, body: dict) -> None:
        document, template = body.get("document"), body.get("template")
        model = body.get("model", self.server.config.get("models", {}).get("extraction"))
        if not isinstance(document, str) or not document.strip() or len(document) > 100000:
            raise AtomError("document must contain 1 to 100000 characters")
        if not isinstance(template, dict) or not template:
            raise AtomError("template must be a nonempty JSON object describing the fields to extract")
        if model != self.server.config.get("models", {}).get("extraction"):
            raise AtomError("model must be the configured NuExtract profile", 400, "invalid_model")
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
            log_event("image generation admitted", queued_images=self.server.gpu_admission.status()["queued_images"])
            response = self._generate_image(body)
        response["execution"] = {"host": "atom-server", "platform": "windows", "location": "windows-gpu", "backend": "stable-diffusion.cpp/cuda", "elapsed_ms": round((time.monotonic() - started) * 1000), "gpu": response.pop("gpu_metrics", {}), "resource_policy": response.pop("resource_policy", {})}
        self._json(200, response)

    def _generate_image(self, body: dict) -> dict:
        prompt = body.get("prompt")
        negative_prompt = body.get("negative_prompt", "static shot, still image, frozen frame, no motion, camera locked, blurry, low quality, text, watermark")
        width, height, steps = body.get("width", 1024), body.get("height", 1024), body.get("steps", 8)
        seed = body.get("seed", -1)
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 2000:
            raise AtomError("prompt must contain 1 to 2000 characters")
        if not isinstance(negative_prompt, str) or len(negative_prompt) > 2000:
            raise AtomError("negative_prompt must contain at most 2000 characters")
        if any(not isinstance(value, int) or value < 256 or value > 2048 or value % 64 for value in (width, height)):
            raise AtomError("width and height must be multiples of 64 between 256 and 2048")
        if not isinstance(steps, int) or not 1 <= steps <= 30:
            raise AtomError("steps must be between 1 and 30")
        if not isinstance(seed, int) or isinstance(seed, bool) or not -1 <= seed <= 4294967295:
            raise AtomError("seed must be -1 for random or an integer from 0 to 4294967295")
        components = self._profile_model_files("image")
        profile = self.server.config["image"]["default_profile"]
        runtime_release = release_managed_text_runtime_for_image(self.server.workspace)
        gpu = nvidia_info()
        minimum_free_mb = int(self.server.config.get("gpu", {}).get("minimum_free_memory_mb", 1280))
        if gpu.get("available") and (gpu.get("memory_free_mb") or 0) < minimum_free_mb:
            raise AtomError(f"GPU memory is busy: image generation needs {minimum_free_mb} MB free; {gpu.get('memory_free_mb')} MB is free", 429, "gpu_busy")
        payload = {"prompt": prompt.strip(), "negative_prompt": negative_prompt.strip(), "width": width, "height": height, "seed": seed, "batch_count": 1,
                   "sample_params": {"sample_steps": steps, "guidance": {"txt_cfg": 1.0}},
                   "model": {"recipe": "z-image-turbo", "models": components}}
        result = self._native_generation("img_gen", payload, collect_gpu=True)
        images = result.get("result", {}).get("images")
        if not isinstance(images, list) or not images or not isinstance(images[0], dict) or not isinstance(images[0].get("b64_json"), str):
            raise AtomError("stable-diffusion.cpp returned no image", 502, "image_response_invalid")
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
            raise AtomError(f"Configured {kind} profile is not registered", 500, f"{kind}_registry_error")
        models_root = (self.server.workspace / "models").resolve()
        result = {}
        for slot, definition in profile.get("components", {}).items():
            path = (self.server.workspace / definition["destination"]).resolve()
            if models_root not in path.parents or not path.is_file():
                raise AtomError(f"{kind.capitalize()} component is missing: {slot}. Run atom start on Windows.", 503, f"{kind}_model_unavailable")
            result[slot] = path.relative_to(models_root).as_posix()
        return result

    def _native_generation(self, mode: str, payload: dict, collect_gpu: bool = False) -> dict:
        probe = image_probe(self.server.config)
        if not probe["model_api"]:
            raise AtomError("stable-diffusion.cpp is not ready. Check atom status and logs/stable-diffusion.log.", 503, "image_runtime_unavailable")
        status, job = image_request(self.server.config, "POST", f"/sdcpp/v1/{mode}", payload)
        job_id = job.get("id")
        if status >= 400 or not isinstance(job_id, str):
            raise AtomError(f"stable-diffusion.cpp rejected the {mode} request: {job}", 502, f"{mode}_failed")
        log_event("generation job accepted", mode=mode, job=job_id)
        gpu_samples: list[dict[str, Any]] = []
        if collect_gpu:
            sample = capture_gpu_sample(self.server.workspace)
            if sample.get("available"):
                gpu_samples.append(sample)
        owner = getattr(self, "job", None)  # the Atom job that asked for this, when one did
        deadline = time.monotonic() + (min(7200.0, owner.deadline_seconds) if owner is not None else 7200.0)
        next_progress = time.monotonic() + 30
        while time.monotonic() < deadline:
            if owner is not None:
                owner.check_cancelled()
            poll_status, result = image_request(self.server.config, "GET", f"/sdcpp/v1/jobs/{urllib.parse.quote(job_id)}")
            if owner is not None:
                progress = result.get("progress")
                done, total = (progress.get("completed"), progress.get("total")) if isinstance(progress, dict) else (None, None)
                owner.report(done / total if isinstance(done, (int, float)) and isinstance(total, (int, float)) and total else None, str(result.get("status", "generating")))
            if poll_status >= 400:
                raise AtomError(f"Could not read generation job status: {result}", 502, f"{mode}_failed")
            if result.get("status") == "completed":
                log_event("generation job completed", mode=mode, job=job_id)
                if collect_gpu:
                    sample = capture_gpu_sample(self.server.workspace)
                    if sample.get("available"):
                        gpu_samples.append(sample)
                    result["_atom_gpu_metrics"] = summarize_gpu_samples(gpu_samples)
                return result
            if result.get("status") in ("failed", "cancelled"):
                error = result.get("error", {})
                log_event("generation job failed", mode=mode, job=job_id, reason=error.get("message", "unknown runtime error"))
                raise AtomError(f"{mode} {result.get('status')}: {error.get('message', 'unknown runtime error')}", 502, f"{mode}_failed")
            if time.monotonic() >= next_progress:
                log_event("generation job progress", mode=mode, job=job_id, status=result.get("status", "running"), progress=result.get("progress", "unknown"))
                next_progress = time.monotonic() + 30
            if collect_gpu:
                sample = capture_gpu_sample(self.server.workspace)
                if sample.get("available"):
                    gpu_samples.append(sample)
            time.sleep(GPU_SAMPLE_INTERVAL_SECONDS if collect_gpu else 2)
        raise AtomError(f"{mode} generation timed out after two hours", 504, f"{mode}_timeout")

    def _video(self, body: dict) -> None:
        prompt = body.get("prompt")
        negative_prompt = body.get("negative_prompt", "static shot, frozen frame, no visible motion, locked camera, abrupt cuts, flicker, warped anatomy, duplicate people, text, logo, watermark")
        width, height = body.get("width", 832), body.get("height", 480)
        frames, fps, steps = body.get("video_frames", 33), body.get("fps", 16), body.get("steps", 20)
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 2000:
            raise AtomError("prompt must contain 1 to 2000 characters")
        if not isinstance(negative_prompt, str) or len(negative_prompt) > 2000:
            raise AtomError("negative_prompt must contain at most 2000 characters")
        if any(not isinstance(value, int) or value % 16 for value in (width, height)) or width > 1280 or height > 720 or width < 256 or height < 256:
            raise AtomError("width and height must be multiples of 16 between 256x256 and 1280x720")
        if not isinstance(frames, int) or not 5 <= frames <= 81 or not isinstance(fps, int) or not 1 <= fps <= 30:
            raise AtomError("video_frames must be 5 to 81 and fps must be 1 to 30")
        if not isinstance(steps, int) or not 1 <= steps <= 50:
            raise AtomError("steps must be between 1 and 50")
        init_image = body.get("init_image")
        if init_image is not None:
            if not isinstance(init_image, str) or len(init_image) > ((MAX_INIT_IMAGE_BYTES * 4 // 3) + 8):
                raise AtomError("init_image must be a base64 PNG or JPEG no larger than 12 MB")
            try:
                image_bytes = base64.b64decode(init_image, validate=True)
            except (ValueError, TypeError) as error:
                raise AtomError("init_image must be valid base64 PNG or JPEG") from error
            if len(image_bytes) > MAX_INIT_IMAGE_BYTES or not (image_bytes.startswith(b"\x89PNG\r\n\x1a\n") or image_bytes.startswith(b"\xff\xd8\xff")):
                raise AtomError("init_image must be a PNG or JPEG no larger than 12 MB")
        video_config = self.server.config.get("video", {})
        profile_id = str(video_config.get("image_to_video_profile")) if init_image is not None else str(video_config.get("default_profile", ""))
        video_states = load_state(self.server.workspace).get("video_profiles", {})
        video_state = video_states.get(profile_id) if isinstance(video_states, dict) else None
        if not isinstance(video_state, dict):
            legacy_state = load_state(self.server.workspace).get("video_profile", {})
            legacy_id = legacy_state.get("id") if isinstance(legacy_state, dict) else None
            is_default_profile = profile_id == str(video_config.get("default_profile", ""))
            video_state = legacy_state if isinstance(legacy_state, dict) and legacy_id in (None, profile_id) and is_default_profile else {}
        if not video_state.get("ready"):
            task = "Image-to-video" if init_image is not None else "Video"
            raise AtomError(f"{task} model is not installed. Run atom start on Windows.", 503, "video_model_unavailable")
        profile = video_config.get("profiles", {}).get(profile_id)
        if not isinstance(profile, dict):
            raise AtomError(f"Video profile is not registered: {profile_id}", 500, "video_registry_error")
        if not video_profile_catalogued(self.server.config, profile_id, image_model_catalog_paths(self.server.config)):
            raise AtomError("Video model is not registered with stable-diffusion.cpp. Run atom start on Windows.", 503, "video_model_unavailable")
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
        log_event("video generation requested", profile=profile_id, frames=frames, resolution=f"{width}x{height}")
        result = self._native_generation("vid_gen", payload)
        media = result.get("result", {})
        encoded = media.get("b64_json") if isinstance(media, dict) else None
        if not isinstance(encoded, str) or media.get("mime_type") != "video/webm":
            raise AtomError("stable-diffusion.cpp returned no WebM video", 502, "video_response_invalid")
        self._json(200, {"status": "completed", "profile": profile_id, "mime_type": "video/webm", "fps": media.get("fps", fps), "frame_count": media.get("frame_count", frames), "b64_json": encoded})
        log_event("video generation completed", profile=profile_id, frames=media.get("frame_count", frames))


def server_running(config: dict) -> bool:
    try:
        health_host = "127.0.0.1" if config["host"] in ("0.0.0.0", "::") else config["host"]
        request = urllib.request.Request(f"http://{health_host}:{config['port']}/health", headers={"Authorization": "Bearer invalid"})
        urllib.request.urlopen(request, timeout=1)
    except urllib.error.HTTPError as error: return error.code == 401
    except OSError: return False
    return True


def mac_connection_urls(config: dict) -> list[str]:
    host, port = str(config["host"]), int(config["port"])
    if host not in ("0.0.0.0", "::"):
        return [f"http://{host}:{port}"]
    addresses = set()
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
            address = item[4][0]
            if not address.startswith("127."):
                addresses.add(address)
    except OSError:
        pass
    if not addresses:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(("8.8.8.8", 80))
                address = probe.getsockname()[0]
                if not address.startswith("127."):
                    addresses.add(address)
        except OSError:
            pass
    return [f"http://{address}:{port}" for address in sorted(addresses)]


def server_message(config: dict, workspace: Path, pairing_code: str | None = None) -> str:
    urls = mac_connection_urls(config)
    if urls:
        address = urllib.parse.urlparse(urls[0]).hostname
    else:
        address = "unavailable (run ipconfig)"
    lines = [f"Windows server IP: {address}"]
    if pairing_code:
        lines.append(f"Pairing code: {pairing_code} (expires in 10 minutes)")
    else:
        lines.append("Create a code: atom pair")
    return "\n".join(lines)


def serve(workspace: Path, pairing_code: str | None = None, marker: str | None = None) -> None:
    config = load_config(workspace)
    pairing_code = pairing_code or os.environ.pop("ATOM_PAIRING_CODE", None)
    if not pairing_code:
        pairing_code, _ = create_pairing(workspace)
    state = load_state(workspace)
    state["server"] = {"pid": os.getpid(), "marker": marker or str(Path(__file__).resolve()), "started_at": int(time.time())}
    save_state(workspace, state)
    server = AtomHTTPServer((config["host"], int(config["port"])), workspace)
    print(server_message(config, workspace, pairing_code))
    try:
        server.serve_forever()
    finally:
        server.server_close()
        state = load_state(workspace)
        if state.get("server", {}).get("pid") == os.getpid():
            state["server"] = None
            save_state(workspace, state)


def cli_start(workspace: Path) -> int:
    config = load_config(workspace)
    pairing_code, _ = create_pairing(workspace)
    if not server_running(config):
        marker = "atom-server-" + uuid.uuid4().hex; logs = workspace / "logs"; logs.mkdir(exist_ok=True)
        log = (logs / "atom.log").open("ab")
        creation = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        environment = os.environ.copy(); environment["ATOM_PAIRING_CODE"] = pairing_code
        try:
            process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--workspace", str(workspace), "--marker", marker, "__serve"], stdout=log, stderr=subprocess.STDOUT, creationflags=creation, env=environment)
        finally:
            log.close()
        state = load_state(workspace); state["server"] = {"pid": process.pid, "marker": marker, "started_at": int(time.time())}; save_state(workspace, state)
        for _ in range(40):
            if server_running(config): break
            if process.poll() is not None: break
            time.sleep(.25)
    if not server_running(config):
        print("Atom did not become ready. See logs/atom.log.", file=sys.stderr)
        return 1
    state = load_state(workspace)
    bootstrap = state.get("bootstrap") if isinstance(state.get("bootstrap"), dict) else {}
    bootstrap_active = bootstrap.get("status") in ("starting", "running") and isinstance(bootstrap.get("pid"), int) and is_owned_process(bootstrap, bootstrap["pid"])
    if not bootstrap_active:
        logs = workspace / "logs"; logs.mkdir(exist_ok=True)
        log = (logs / "bootstrap.log").open("ab")
        marker = "atom-bootstrap-" + uuid.uuid4().hex
        creation = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        try:
            process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--workspace", str(workspace), "--marker", marker, "__prepare"], stdout=log, stderr=subprocess.STDOUT, creationflags=creation)
        finally:
            log.close()
        state = load_state(workspace); state["bootstrap"] = {"status": "starting", "pid": process.pid, "marker": marker, "started_at": int(time.time()), "log": "logs/bootstrap.log"}; save_state(workspace, state)
    print(server_message(config, workspace, pairing_code))
    return 0


def cli_stop(workspace: Path) -> int:
    state = load_state(workspace); record = state.get("server")
    if not record:
        stopped, error = stop_hyperframes_processes(workspace)
        if not stopped:
            print(error or "Could not safely stop HyperFrames services.", file=sys.stderr)
            return 1
        print("Atom is not running.")
        return 0
    pid = record.get("pid")
    if not isinstance(pid, int) or not pid_alive(pid):
        stopped, error = stop_hyperframes_processes(workspace)
        if not stopped:
            print(error or "Could not safely stop HyperFrames services.", file=sys.stderr)
            return 1
        state["server"] = None; save_state(workspace, state)
        print("Atom was not running. Removed stale state.")
        return 0
    if not is_owned_process(record, pid): print("Cannot verify Atom process ownership. No process was stopped.", file=sys.stderr); return 1
    hyperframes_stopped, hyperframes_error = stop_hyperframes_processes(workspace)
    if not hyperframes_stopped:
        print(hyperframes_error or "Could not safely stop HyperFrames services.", file=sys.stderr)
        return 1
    try: stop_managed_runtime(workspace)
    except AtomError: pass
    image_process = state.get("image_process") if isinstance(state.get("image_process"), dict) else None
    if image_process and isinstance(image_process.get("pid"), int) and is_owned_process(image_process, image_process["pid"], (state.get("image_runtime") or {}).get("executable")):
        if os.name == "nt": subprocess.run(["taskkill", "/PID", str(image_process["pid"]), "/T", "/F"], capture_output=True)
        else: os.kill(image_process["pid"], signal.SIGTERM)
    bootstrap = state.get("bootstrap") if isinstance(state.get("bootstrap"), dict) else None
    if bootstrap and isinstance(bootstrap.get("pid"), int) and is_owned_process(bootstrap, bootstrap["pid"]):
        if os.name == "nt": subprocess.run(["taskkill", "/PID", str(bootstrap["pid"]), "/T", "/F"], capture_output=True)
        else: os.kill(bootstrap["pid"], signal.SIGTERM)
    if os.name == "nt": subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else: os.kill(pid, signal.SIGTERM)
    state["server"] = None; save_state(workspace, state); print("Atom stopped."); return 0


def status_entry(ready: bool, bootstrap: dict, detail: str) -> dict[str, str]:
    if ready:
        return {"status": "ready"}
    state = str(bootstrap.get("status", "not_started"))
    if state in ("starting", "running"):
        return {"status": "preparing", "detail": "Atom is preparing this service."}
    if state == "failed":
        return {"status": "failed", "detail": str(bootstrap.get("detail", detail))}
    return {"status": "stopped", "detail": detail}


def capability_status(service: dict[str, str], name: str) -> dict[str, str]:
    if service["status"] == "ready":
        return {"status": "ready"}
    if service["status"] == "preparing":
        return {"status": "preparing", "detail": "Atom is preparing the required service."}
    return {"status": "blocked", "detail": service.get("detail", f"The {name} service is not ready.")}


def video_profile_is_ready(state: dict[str, Any], profile_id: str, allow_legacy_default: bool = False) -> bool:
    if not profile_id:
        return False
    registered = state.get("video_profiles") if isinstance(state.get("video_profiles"), dict) else {}
    profile_state = registered.get(profile_id)
    legacy = state.get("video_profile") if isinstance(state.get("video_profile"), dict) else {}
    if not isinstance(profile_state, dict) and (legacy.get("id") == profile_id or (allow_legacy_default and legacy.get("id") is None)):
        profile_state = legacy
    if not isinstance(profile_state, dict) or not profile_state.get("ready"):
        return False
    components = profile_state.get("components", {})
    return isinstance(components, dict) and all(Path(str(path)).is_file() for path in components.values())


def node_status(workspace: Path, config: dict) -> dict[str, Any]:
    state = load_state(workspace)
    bootstrap = state.get("bootstrap") if isinstance(state.get("bootstrap"), dict) else {"status": "not_started"}
    probe = runtime_probe(config)
    text = status_entry(bool(probe["port_open"] and probe["health"] and probe["models"]), bootstrap, "Text generation is not running.")
    image_probe_result = image_probe(config)
    image = status_entry(bool(image_probe_result["model_api"] and image_probe_result["models"]), bootstrap, "Image generation is not running.")
    video_config = config.get("video", {})
    video_id = str(video_config.get("default_profile", ""))
    image_video_id = str(video_config.get("image_to_video_profile", ""))
    diffusion_runtime_ready = bool(image_probe_result["model_api"] and image_probe_result["models"])
    catalog_paths = image_model_catalog_paths(config) if diffusion_runtime_ready else None
    video = status_entry(diffusion_runtime_ready and video_profile_is_ready(state, video_id, allow_legacy_default=True) and video_profile_catalogued(config, video_id, catalog_paths), bootstrap, "Text-to-video is not installed or registered with stable-diffusion.cpp.")
    image_video = status_entry(diffusion_runtime_ready and video_profile_is_ready(state, image_video_id) and video_profile_catalogued(config, image_video_id, catalog_paths), bootstrap, "Image-to-video is not installed or registered with stable-diffusion.cpp.")
    capabilities = {
        "text": capability_status(text, "text"),
        "code": capability_status(text, "text"),
        "decision": capability_status(text, "text"),
        "extraction": capability_status(text, "text"),
        "image": capability_status(image, "image"),
        "video": capability_status(video, "video"),
        "text_to_video": capability_status(video, "text-to-video"),
        "image_to_video": capability_status(image_video, "image-to-video"),
    }
    addresses = mac_connection_urls(config)
    report = {
        "server": {"status": "running" if server_running(config) else "stopped", "version": SERVER_VERSION, "address": addresses[0] if addresses else None},
        "capabilities": {name: capability["status"] for name, capability in capabilities.items()},
        "inference": {"text_acceleration": llama_acceleration_status(config, workspace)},
    }
    return report


def cli_status(workspace: Path) -> int:
    print(json.dumps(node_status(workspace, load_config(workspace)), indent=2))
    return 0


def cli_pair(workspace: Path) -> int:
    code, _ = create_pairing(workspace)
    print(f"Pairing code: {code}\nThe code expires in 10 minutes and works once.\nOn the Mac: atom connect")
    return 0


def cli_revoke(workspace: Path, identifier: str) -> int:
    client = revoke_client(workspace, identifier)
    print(json.dumps({"revoked": client}, indent=2))
    return 0


def cli_version(workspace: Path) -> int:
    print(f"{SERVER_PACKAGE} {SERVER_VERSION}")
    return 0


JobShim._generate_image = AtomHandler._generate_image  # type: ignore[attr-defined]
JobShim._profile_model_files = AtomHandler._profile_model_files  # type: ignore[attr-defined]
JobShim._native_generation = AtomHandler._native_generation  # type: ignore[attr-defined]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="atom"); parser.add_argument("--version", action="version", version=f"{SERVER_PACKAGE} {SERVER_VERSION}"); parser.add_argument("--workspace", type=Path, default=default_workspace()); parser.add_argument("--marker", help=argparse.SUPPRESS)
    parser.add_argument("command", metavar="COMMAND", help="pair, revoke, start, status, stop, or version"); parser.add_argument("identifier", nargs="?"); args = parser.parse_args(argv)
    initialize_workspace(args.workspace)
    if args.command not in {"pair", "revoke", "start", "stop", "status", "version", "__serve", "__prepare"}:
        parser.error(f"unknown command: {args.command}")
    if args.command == "revoke":
        if not args.identifier: parser.error("revoke requires a client name or ID")
        return cli_revoke(args.workspace, args.identifier)
    if args.command == "__serve": return serve(args.workspace, marker=args.marker)
    if args.command == "__prepare": prepare_services(args.workspace); return 0
    return {"pair": cli_pair, "start": cli_start, "stop": cli_stop, "status": cli_status, "version": cli_version}[args.command](args.workspace)


if __name__ == "__main__":
    raise SystemExit(main())
